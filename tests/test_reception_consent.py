"""P3: install-level reception consent, the generic enroller registry and the enrollment ledger.

Everything runs in temporary folders: a fake %USERPROFILE% with a .claude home and .rec account slots, a temporary
xdev root, a temporary managed-settings folder and an empty policy registry view. No real Claude profile, key,
token, settings file or scheduled task is touched.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from src.adapters import claude, claude_reception, inprocess_cli
from src.runtime import reception_consent as rc

try:
    from test_claude_pipe_route import PipeRouteBase
    from test_claude_wake_routes import CHAT
except ImportError:  # pragma: no cover - loaded as tests.<name>
    from tests.test_claude_pipe_route import PipeRouteBase
    from tests.test_claude_wake_routes import CHAT


CRLF_SETTINGS = (b'{\r\n    "model": "m",\r\n    "hooks": {\r\n        "Stop": [\r\n            {\r\n'
                 b'                "hooks": [\r\n                    {\r\n                        "type": "command",\r\n'
                 b'                        "command": "echo user"\r\n                    }\r\n                ]\r\n'
                 b'            }\r\n        ]\r\n    }\r\n}\r\n')


class ReceptionBase(PipeRouteBase):
    def setUp(self):
        super().setUp()
        self.profile = self.tmp / "userprofile"
        self.profile.mkdir()
        self.enterContext(patch.dict(os.environ, {"USERPROFILE": str(self.profile), "HOME": str(self.profile)}))
        self.enterContext(patch.object(claude_reception, "SETTLE_SECONDS", 0))
        self.addCleanup(rc.unregister, "demo")

    def home(self, relative):
        path = self.profile / relative
        path.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def snapshot(*homes):
        return {str(h): ((h / "settings.json").read_bytes() if (h / "settings.json").exists() else None) for h in homes}

    @staticmethod
    def data(home):
        return json.loads((home / "settings.json").read_text(encoding="utf-8-sig"))

    def rows(self):
        path = self.root / "state" / "reception" / "ledger.sqlite3"
        if not path.exists():
            return []
        with closing(sqlite3.connect(path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute("SELECT * FROM reception_ledger ORDER BY id")]

    def by_home(self, out, client="claude"):
        entry = next(e for e in out["clients"] if e["client"] == client)
        return {os.path.normcase(str(Path(h["home"]).resolve())): h for h in entry["homes"]}

    def key(self, home):
        return os.path.normcase(str(Path(home).resolve()))


class InstallConsentTests(ReceptionBase):
    def test_consent_is_recorded_every_discovered_home_enrolled_idempotently_and_restored_exactly(self):
        default = self.home(".claude")
        (default / "settings.json").write_bytes(CRLF_SETTINGS)
        slot_a = self.home(".rec/claude/accounts/111/config")  # no settings.json yet
        slot_b = self.home(".rec/claude/accounts/222/config")
        (slot_b / "settings.json").write_bytes(b'{"crossSessionInbound": "hold", "env": {"X": "1"}}')
        self.home(".rec/claude/accounts/333")  # no config folder: not a Claude home
        (self.profile / ".rec/claude/accounts/notes.txt").write_text("not a slot", encoding="utf-8")
        before = self.snapshot(default, slot_a, slot_b)

        out = rc.setup(self.root, by="install", product_version="1.1.5-review.10")
        record = rc.consent(self.root)
        self.assertEqual((record["state"], record["scope"], record["consent_version"], record["by"],
                          record["product_version"]), ("granted", "reception", 1, "install", "1.1.5-review.10"))
        self.assertIn("fixed notes only", record["covers"]["en"])
        homes = self.by_home(out)
        self.assertEqual(set(homes), {self.key(default), self.key(slot_a), self.key(slot_b)})
        self.assertEqual({h["status"] for h in homes.values()}, {"enrolled"})
        self.assertEqual(out["counts"]["enrolled"], 3)
        for home in (default, slot_a, slot_b):
            data = self.data(home)
            self.assertEqual(sorted(e for e in data["hooks"] if e != "Stop"), ["CwdChanged", "FileChanged", "SessionStart"])
            self.assertNotIn("matcher", json.dumps(data))
        self.assertEqual(self.data(default)["crossSessionInbound"], "accept")
        self.assertEqual(self.data(default)["hooks"]["Stop"][0]["hooks"][0]["command"], "echo user")
        self.assertEqual(self.data(slot_a)["crossSessionInbound"], "accept")
        # The user's own explicit hold is kept, and said so.
        self.assertEqual(self.data(slot_b)["crossSessionInbound"], "hold")
        self.assertEqual(homes[self.key(slot_b)]["requirements"]["claude.inbound_accept"], "kept_user_setting")
        self.assertEqual(self.data(slot_b)["env"], {"X": "1"})
        # Every change is in the ledger with its previous state.
        rows = self.rows()
        self.assertEqual([(r["action"], r["trigger"]) for r in rows], [("enroll", "install")] * 3)
        self.assertTrue(all(json.loads(r["previous"])["enrolled_before"] is False for r in rows))
        # The user's right to know: a plain notice in both languages.
        zh, en = out["user_notice"]["zh"], out["user_notice"]["en"]
        for text in (str(default), "--no-reception-setup", "--disable-claude-hook", "rollback", "固定格式便条",
                     "不再逐个询问", "--reception-status"):
            self.assertIn(text, zh)
        for text in (str(slot_a), "--no-reception-setup", "fixed note", "learned route", "without asking again"):
            self.assertIn(text, en)

        after = self.snapshot(default, slot_a, slot_b)
        again = rc.setup(self.root, by="upgrade", product_version="1.1.5-review.10")
        self.assertEqual((again["counts"]["unchanged"], again["counts"]["enrolled"], again["counts"]["updated"]),
                         (3, 0, 0))
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(self.snapshot(default, slot_a, slot_b), after)

        undone = rc.restore_all(self.root, reason="uninstall")
        self.assertEqual({h["status"] for h in undone["homes"]}, {"restored_exact"})
        self.assertEqual(self.snapshot(default, slot_a, slot_b), before)
        self.assertTrue(all(r["restored_at"] for r in self.rows()))
        # A later upgrade under the same consent sets the homes up again (the restore was not the user's choice).
        third = rc.setup(self.root, by="upgrade", product_version="1.1.5-review.10")
        self.assertEqual(third["counts"]["enrolled"], 3)

    def test_a_home_enrolled_before_is_refreshed_and_put_back_to_its_old_entries(self):
        old = self.home(".rec/claude/accounts/59/config")
        (old / "settings.json").write_bytes(b'{\n  "model": "m"\n}\n')
        self.slot = old
        self.enable()  # enrolled by hand earlier: simulate the older hook set (no CwdChanged, no accept)
        data = self.data(old)
        data["hooks"].pop("CwdChanged")
        data.pop("crossSessionInbound")
        (old / "settings.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        with closing(sqlite3.connect(self.root / "state" / "claude-file-hook" / "profiles.sqlite3")) as db, db:
            db.execute("DELETE FROM claude_inbound_settings")
        before = self.snapshot(old)
        out = rc.setup(self.root, by="upgrade", product_version="t")
        self.assertEqual(self.by_home(out)[self.key(old)]["status"], "updated")
        self.assertIn("CwdChanged", self.data(old)["hooks"])
        self.assertEqual(self.data(old)["crossSessionInbound"], "accept")
        undone = rc.restore_all(self.root, reason="rollback")
        self.assertEqual([h["status"] for h in undone["homes"]], ["restored_exact"])
        self.assertEqual(self.snapshot(old), before)


class SendAndLearnedRouteTests(ReceptionBase):
    def test_a_send_to_a_chat_in_a_home_met_for_the_first_time_sets_it_up_and_says_so(self):
        rc.setup(self.root, by="install", product_version="t")  # consent; no Claude home yet
        self.slot = self.home(".rec/claude/accounts/555/config")  # a slot created after the install
        self.transcript()  # the chat is already running there
        out = self.send("rc-new")
        native = out["session_notification"]
        setup = native["reception_setup"]
        self.assertEqual((setup["state"], setup["trigger"], setup["effect"], setup["consent"]),
                         ("applied", "send", "running_chat_next_start", "install"))
        self.assertIn("next start", setup["note"])
        self.assertIn("下次启动", setup["note_zh"])
        self.assertNotIn(str(self.slot), json.dumps(setup))  # no local path in the send result
        self.assertEqual(self.data(self.slot)["crossSessionInbound"], "accept")
        self.assertIn("CwdChanged", self.data(self.slot)["hooks"])
        rows = self.rows()
        self.assertEqual([(r["trigger"], r["letter"]) for r in rows], [("send", "rc-new")])
        self.assertEqual(out["native_attempt"]["reception_setup"]["state"], "applied")
        self.assertNotIn("note", out["native_attempt"]["reception_setup"])  # codes only in the stored summary
        observed = self.status("rc-new")["recipient_observation"]
        observed = observed.get("evidence") or observed
        self.assertEqual([(e["trigger"], e["letter"]) for e in observed["reception_setup"]], [("send", "rc-new")])
        # The chat starts with the hooks: the next letter takes the file hook route and nothing is set up again.
        self.start(pid=731)
        second = self.send("rc-next")["session_notification"]
        self.assertEqual((second["backend"], second["error_code"]),
                         ("documented_file_changed_hook", "CLAUDE_HOOK_SIGNAL_WRITTEN"))
        self.assertNotIn("reception_setup", second)
        self.assertEqual(len(self.rows()), 1)

    def test_a_learned_route_that_needs_reception_gets_it_under_consent_and_the_same_send_writes(self):
        rc.setup(self.root, by="install", product_version="t")
        default = self.home(".claude")
        copy = self.home(".rec/claude/accounts/9/config")  # a copied slot carries the same transcript
        self.slot = default
        before = self.snapshot(default)
        self.transcript()
        (copy / "projects" / "work").mkdir(parents=True)
        (copy / "projects" / "work" / f"{CHAT}.jsonl").write_text("{}\n", encoding="utf-8")
        self.register_pipe(home=default)
        self.mode("bypassPermissions")
        with patch.object(claude, "_candidate_homes", return_value=([default], False)):
            out = self.send_letter("rc-route", queue=False)
        native = out["session_notification"]
        pipe = native["native_pipe"]
        self.assertEqual((pipe["reception_setup"]["state"], pipe["reception_setup"]["route"],
                          pipe["reception_setup"]["trigger"]), ("applied", "native_pipe", "learned_route"))
        self.assertEqual(pipe["status"], "written_unverified")
        self.assertEqual(pipe["inbound_policy"]["effective"], "accept")
        self.assertEqual(len(self.writes), 1)  # delivered in the same send
        self.assertTrue(native["reception_setup"]["note"].startswith("xdev set this chat's Claude profile to accept"))
        self.assertEqual(self.data(default), {"crossSessionInbound": "accept"})  # only the route's requirement
        rows = self.rows()
        self.assertEqual([(r["trigger"], r["route"], r["letter"], json.loads(r["requirements"])) for r in rows],
                         [("learned_route", "native_pipe", "rc-route", ["claude.inbound_accept"])])
        rc.restore_all(self.root, reason="rollback")
        self.assertEqual(self.snapshot(default), before)

    def test_requirements_outside_reception_are_refused_with_a_clear_message_and_never_applied(self):
        calls = []
        names = ("demo.note", "demo.token", "demo.elevate", "demo.run", "demo.body", "demo.oneway")
        demo = rc.Enroller(
            client="demo", label="Demo",
            requirements=(rc.Requirement("demo.note", effect="deliver_fixed_notice"),
                          rc.Requirement("demo.token", effect="credential"),
                          rc.Requirement("demo.elevate", effect="permission_escalation"),
                          rc.Requirement("demo.run", effect="act_for_recipient"),
                          rc.Requirement("demo.body", effect="deliver_fixed_notice", injects="letter_body"),
                          rc.Requirement("demo.oneway", effect="admit_fixed_notice", reversible=False)),
            routes={"note": ("demo.note",), "token": ("demo.token",), "mixed": ("demo.note", "demo.elevate")},
            discover=lambda root: [{"home": "demo-home", "known": "new"}],
            inspect=lambda root, home, refresh=False: {"requirements": {n: {"status": "unmet"} for n in names}},
            enroll=lambda root, home, wanted: calls.append(("enroll", tuple(wanted))) or {
                "changed": True, "previous": {"names": list(wanted)}, "applied": {},
                "requirements": {n: "met" for n in wanted}},
            restore=lambda root, home, previous: calls.append(("restore", tuple(previous["names"]))) or {
                "status": "restored_exact"},
            home_key=lambda home: str(home))
        rc.register(demo)
        self.assertEqual({r.name: rc.scope_check(r) for r in demo.requirements},
                         {"demo.note": None, "demo.token": "credential", "demo.elevate": "permission_escalation",
                          "demo.run": "act_for_recipient", "demo.body": "injects_content",
                          "demo.oneway": "irreversible"})
        self.assertEqual(rc.ensure(self.root, "demo", "demo-home", route="note")["state"], "not_consented")
        self.assertEqual(calls, [])
        out = rc.setup(self.root, by="install", product_version="t")
        demo_home = self.by_home(out, "demo")
        entry = next(iter(demo_home.values()))
        self.assertEqual(entry["status"], "enrolled")
        self.assertEqual(sorted(r["code"] for r in entry["refused"]),
                         ["act_for_recipient", "credential", "injects_content", "irreversible",
                          "permission_escalation"])
        self.assertEqual(calls, [("enroll", ("demo.note",))])
        token = rc.ensure(self.root, "demo", "demo-home", route="token", trigger="learned_route", letter="m1")
        self.assertEqual(token["state"], "refused_out_of_scope")
        self.assertEqual(token["refused"][0]["code"], "credential")
        self.assertIn("超出了收信范围", token["refused"][0]["message"]["zh"])
        self.assertIn("outside the reception scope", token["refused"][0]["message"]["en"])
        self.assertEqual(calls, [("enroll", ("demo.note",))])  # nothing applied for the refused route
        mixed = rc.ensure(self.root, "demo", "demo-home", route="mixed", trigger="learned_route")
        self.assertEqual((mixed["state"], [r["code"] for r in mixed["refused"]]), ("applied", ["permission_escalation"]))
        self.assertEqual(calls[-1], ("enroll", ("demo.note",)))
        refusals = [r for r in self.rows() if r["action"] == "refused"]
        self.assertEqual(len(refusals), 7)
        self.assertTrue(all(r["previous"] is None for r in refusals))
        rc.restore_all(self.root, reason="rollback")
        self.assertEqual(calls[-1], ("restore", ("demo.note",)))  # restored to the first entry's previous state
        self.assertEqual(sum(1 for c in calls if c[0] == "restore"), 1)


class PolicyAndUserChoiceTests(ReceptionBase):
    def test_an_organization_policy_is_reported_and_never_overridden(self):
        default = self.home(".claude")
        (default / "settings.json").write_bytes(b'{"model": "m"}\n')
        before = self.snapshot(default)
        (self.managed / "managed-settings.json").write_text(
            '{"crossSessionInbound": "hold", "allowManagedHooksOnly": true}', encoding="utf-8")
        out = rc.setup(self.root, by="install", product_version="t")
        entry = self.by_home(out)[self.key(default)]
        self.assertEqual(entry["status"], "blocked")
        self.assertEqual(entry["requirements"], {"claude.file_hook": "blocked_by_managed_policy",
                                                 "claude.inbound_accept": "blocked_by_managed_policy"})
        self.assertEqual(out["counts"]["blocked"], 1)
        self.assertEqual(self.snapshot(default), before)
        self.assertEqual(self.rows(), [])
        self.assertIn("被组织策略挡住、未改：1", out["user_notice"]["zh"])
        # The organization lifts only its hook rule: hooks are set up, the inbound hold stays the organization's.
        (self.managed / "managed-settings.json").write_text('{"crossSessionInbound": "hold"}', encoding="utf-8")
        out = rc.setup(self.root, by="upgrade", product_version="t")
        entry = self.by_home(out)[self.key(default)]
        self.assertEqual((entry["status"], entry.get("blocked")), ("enrolled", True))
        self.assertEqual(entry["requirements"]["claude.inbound_accept"], "blocked_by_managed_policy")
        self.assertNotIn("crossSessionInbound", self.data(default))
        self.assertIn("SessionStart", self.data(default)["hooks"])
        self.assertEqual((out["counts"]["enrolled"], out["counts"]["blocked"]), (1, 1))
        # A send never overrides it either.
        self.slot = default
        self.transcript()
        self.assertIsNone(claude_reception.before_send(self.root, "m-x", CHAT))

    def test_user_disable_is_a_sticky_opt_out_status_lists_the_ledger_and_undo_restores(self):
        earlier = self.home(".rec/claude/accounts/8/config")
        self.slot = earlier
        self.enable()
        self.cli(["ai", "--disable-claude-hook", "--claude-home", str(earlier)])  # off before any consent
        earlier_bytes = self.snapshot(earlier)
        default = self.home(".claude")
        slot = self.home(".rec/claude/accounts/7/config")
        before = self.snapshot(default, slot)
        out = rc.setup(self.root, by="install", product_version="t")
        homes = self.by_home(out)
        self.assertEqual(homes[self.key(earlier)]["reason"], "disabled_by_user_earlier")
        self.assertEqual((homes[self.key(default)]["status"], homes[self.key(slot)]["status"]), ("enrolled", "enrolled"))
        self.assertEqual(self.snapshot(earlier), earlier_bytes)
        # The user turns one home off by hand: a sticky opt-out; that home's entry is no longer the ledger's.
        off = self.cli(["ai", "--disable-claude-hook", "--claude-home", str(slot)])
        self.assertEqual(off["reception_choice"], {"client": "claude", "choice": "disabled", "superseded_entries": 1})
        self.assertEqual(self.snapshot(slot)[str(slot)], before[str(slot)])
        again = self.by_home(rc.setup(self.root, by="upgrade", product_version="t"))
        self.assertEqual(again[self.key(slot)]["reason"], "opted_out_by_user")
        # A send to a chat in that home does not set it up, and says why.
        self.slot = slot
        self.transcript()
        native = self.send("rc-off")["session_notification"]
        self.assertEqual(native["reception_setup"]["state"], "opted_out")
        self.assertIn("turned xdev reception off", native["reception_setup"]["note"])
        self.assertEqual(self.snapshot(slot)[str(slot)], before[str(slot)])
        # Status and checks list the ledger.
        listed = self.cli(["ai", "--reception-status"])
        self.assertEqual(listed["consent"], "granted")
        self.assertEqual(listed["open_entries"], 1)
        self.assertEqual({(c["choice"], c["source"]) for c in listed["user_choices"]},
                         {("disabled", "cli"), ("disabled", "disabled_before_consent")})
        check = self.cli(["ai", "--check", "--client", "claude", "--session", CHAT])
        self.assertEqual(check["reception"]["consent"], "granted")
        self.assertTrue(check["reception"]["entries"])
        # MCP cannot undo; the local CLI can, and it restores the recorded previous state.
        refused = inprocess_cli.invoke(["ai", "--reception-undo"], root=self.root)
        self.assertFalse(refused["ok"])
        self.assertEqual(rc.consent(self.root)["state"], "granted")
        undo = self.cli(["ai", "--reception-undo"])
        self.assertEqual(undo["consent"], "declined")
        self.assertEqual([h["status"] for h in undo["undone"]["homes"]], ["restored_exact"])
        self.assertEqual(self.snapshot(default)[str(default)], before[str(default)])
        self.assertIn("--reception-setup", undo["user_notice"]["zh"])
        # After the undo, sends set nothing up.
        self.slot = default
        self.transcript()
        self.assertIsNone(claude_reception.before_send(self.root, "m-y", CHAT))
        kept = rc.setup(self.root, by="upgrade", product_version="t")
        self.assertEqual(kept["action"], "kept_opt_out")


class UndoFieldByFieldTests(ReceptionBase):
    """review.11 B2: undo reverts only the fields this install wrote and that still hold xdev's value."""

    def edit(self, home, **values):
        data = self.data(home)
        data.update(values)
        (home / "settings.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def drop_field_records(self):
        """Make the ledger rows look like review.10 rows (no per-field write record)."""
        path = self.root / "state" / "reception" / "ledger.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            for row_id, applied in db.execute("SELECT id, applied FROM reception_ledger").fetchall():
                value = json.loads(applied)
                value.pop("fields", None)
                db.execute("UPDATE reception_ledger SET applied=? WHERE id=?", (json.dumps(value, sort_keys=True), row_id))

    def run_case(self, *, review10_rows):
        kept = self.home(".claude")  # Codex's counterexample: the user's own hold, kept by the install
        (kept / "settings.json").write_bytes(b'{\n  "crossSessionInbound": "hold",\n  "model": "a"\n}\n')
        written = self.home(".rec/claude/accounts/1/config")  # xdev writes accept; the user changes it to hold
        untouched = self.home(".rec/claude/accounts/2/config")
        (untouched / "settings.json").write_bytes(b'{"env": {"X": "1"}}')
        before = self.snapshot(untouched)
        setup = rc.setup(self.root, by="install", product_version="t")
        out = self.by_home(setup)
        self.assertEqual(out[self.key(kept)]["requirements"]["claude.inbound_accept"], "kept_user_setting")
        # review.11 (I4): chats that were already running are told to reopen once.
        self.assertIn("重开一次", setup["user_notice"]["zh"])
        self.assertIn("reopen each of them once", setup["user_notice"]["en"])
        if review10_rows:
            self.drop_field_records()
        else:
            fields = {json.loads(r["applied"])["fields"]["crossSessionInbound"] for r in self.rows()}
            self.assertEqual(fields, {"kept_user_setting", "written"})
        self.edit(kept, crossSessionInbound="accept", model="b")
        self.edit(written, crossSessionInbound="hold")
        undo = self.cli(["ai", "--reception-undo"])
        homes = {self.key(h["home"]): h for h in undo["undone"]["homes"]}
        self.assertEqual(self.data(kept), {"crossSessionInbound": "accept", "model": "b"})
        self.assertEqual(homes[self.key(kept)]["inbound"], "kept_user_setting")
        self.assertEqual(self.data(written), {"crossSessionInbound": "hold"})
        self.assertEqual(self.snapshot(untouched), before)
        self.assertEqual(homes[self.key(untouched)]["status"], "restored_exact")
        self.assertTrue(all(r["restored_at"] for r in self.rows()))

    def test_undo_keeps_the_users_later_accept_on_a_field_the_install_kept(self):
        self.run_case(review10_rows=False)

    def test_review10_ledger_rows_are_undone_by_their_applied_record(self):
        self.run_case(review10_rows=True)

    def test_a_row_without_a_readable_write_record_leaves_the_inbound_value_alone(self):
        home = self.home(".claude")
        (home / "settings.json").write_bytes(b'{"model": "m"}')
        rc.setup(self.root, by="install", product_version="t")
        self.assertEqual(self.data(home)["crossSessionInbound"], "accept")
        with closing(sqlite3.connect(self.root / "state" / "reception" / "ledger.sqlite3")) as db, db:
            db.execute("UPDATE reception_ledger SET applied=NULL")
        undo = self.cli(["ai", "--reception-undo"])
        self.assertEqual(self.data(home), {"model": "m", "crossSessionInbound": "accept"})  # hooks gone; value kept
        self.assertEqual(undo["undone"]["homes"][0]["inbound"], "kept_unverified")


if __name__ == "__main__":
    unittest.main()
