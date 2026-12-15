import importlib.util
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


spec = importlib.util.spec_from_file_location(
    "paired_folder_mail", Path(__file__).with_name("paired-folder-mail.py")
)
mail = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mail)


class MailTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.cleanup_tmp)
        self.base = Path(self.tmp.name)
        self.state = self.base / "state"
        self.share = self.base / "share"
        self.root = self.base / "runtime"
        self.root.mkdir()
        (self.root / "launch.py").touch()
        self.inbox = []
        self.calls = []
        self.sent = {}
        self.lose_result = False
        self.enroll()

    def enroll(self, peer="peer-s"):
        return mail.init(
            self.state, self.share, self.root, "dot-root", "WIN", "dsh", peer, self.call
        )

    def call(self, cfg, args):
        self.calls.append(args)

        def value(flag):
            return args[args.index(flag) + 1]

        if args[0] == "whoami":
            return {"device": "LAP"}
        if args[0] == "inbox":
            self.assertEqual(value("--from"), "WIN")
            self.assertEqual(value("--from-session"), "peer-s")
            self.assertEqual(value("--as-client"), "paired-folder")
            self.assertEqual(value("--as-session"), "dot-root")
            return {
                "messages": [m for m in self.inbox if m["seq"] > int(value("--after"))][
                    : mail.BATCH
                ]
            }
        if args[0] == "read":
            return {
                "id": args[1],
                "status": "read",
                "read_by_endpoint": dict(
                    device="LAP", client="paired-folder", session="dot-root"
                ),
            }
        if args[0] == "wait":
            return {"message": self.sent.get(value("--id"))}
        if args[0] == "send":
            mid = value("--id")
            self.assertNotIn(mid, self.sent)
            local, peer = mail.endpoints(cfg)
            self.assertEqual(value("--to"), peer["device"])
            self.assertEqual(value("--return-client"), local["client"])
            self.assertEqual(value("--return-session"), local["session"])
            self.sent[mid] = {
                "id": mid,
                "from": "LAP",
                "to": "WIN",
                "sender_endpoint": local,
                "recipient_identity": peer,
                "reply_to": value("--reply-to") if "--reply-to" in args else None,
                "subject": next(
                    s.split("=", 1)[1] for s in args if s.startswith("--subject=")
                ),
                "text": next(
                    s.split("=", 1)[1] for s in args if s.startswith("--text=")
                ),
            }
            if self.lose_result:
                raise subprocess.TimeoutExpired("xdev", 1)
            return {"session_accepted": True, "id": mid}
        self.fail(args[0])

    def source(self, mid="incoming", seq=1):
        return {
            "id": mid,
            "seq": seq,
            "from": "legacy-desk",
            "to": "legacy-lap",
            "canonical_addresses": {"from": "WIN", "to": "LAP"},
            "sender_endpoint": {
                "device": "legacy-desk",
                "client": "dsh",
                "session": "peer-s",
            },
            "recipient_identity": {
                "device": "legacy-lap",
                "client": "paired-folder",
                "session": "dot-root",
            },
            "kind": "message",
            "text": "body",
            "subject": "Topic",
        }

    def request(self, slot, op, **fields):
        path = self.share / slot / (op + ".json")
        mail.put(path, dict(op_id=op, **fields))
        return path

    def result(self, op):
        return mail.read_request(self.share / "results" / (op + ".json"))

    def step(self):
        return mail.step(self.state, self.call)

    def test_two_directions_explicit_read_and_reenroll(self):
        self.inbox = [self.source()]
        self.request("out", "first", subject="我方发起", text="--host elsewhere")
        self.step()
        self.assertEqual(self.result("first")["status"], "session_accepted")
        self.assertEqual(mail.pending(self.state)["pending"], ["incoming"])
        self.assertEqual(
            mail.read_request(self.share / "in" / "incoming.json")["text"], "body"
        )
        self.assertFalse(any(a[0] == "read" for a in self.calls))
        self.request("read", "opened", message_id="incoming")
        self.request("out", "respond", subject="原信", text="答复", reply_to="incoming")
        self.enroll()
        self.step()
        self.assertEqual(self.result("opened")["status"], "read")
        self.assertEqual(mail.pending(self.state)["pending"], [])
        self.assertEqual(
            self.sent[self.result("respond")["message_id"]]["reply_to"], "incoming"
        )
        self.step()
        self.assertEqual(sum(a[0] == "send" for a in self.calls), 2)
        with self.assertRaisesRegex(ValueError, "enrollment_conflict"):
            self.enroll(peer="other-session")

    def test_timeout_uses_readonly_reconciliation_even_after_restart(self):
        self.lose_result = True
        self.request("out", "one", subject="First", text="some text")
        self.step()
        self.assertEqual(self.result("one")["status"], "unknown")
        self.enroll()
        self.step()

        def due():
            with closing(sqlite3.connect(self.state / "mail.sqlite")) as db, db:
                db.execute("UPDATE ops SET retry_after=0")

        mid = self.result("one")["message_id"]
        self.sent[mid]["subject"] = "Different"
        due()
        self.step()
        self.assertEqual(self.result("one")["status"], "unknown")
        self.sent[mid]["subject"] = "First"
        due()
        self.step()
        self.assertEqual(self.result("one")["status"], "mailbox_received")
        self.assertEqual(sum(a[0] == "send" for a in self.calls), 1)

    def test_cannot_redirect_or_ack_unexported_item(self):
        second = self.source("mail2", 2)
        second["recipient_identity"]["session"] = "different"
        third = self.source("mail3", 3)
        third["kind"] = "receipt"
        self.inbox = [self.source(), second, third]
        self.request("out", "redirect", subject="x", text="y", to="arbitrary")
        self.request("read", "forged", message_id="mail2")
        self.request("out", "badpath", subject="x", text="y", reply_to="../../other")
        self.request("out", "third", subject="x", text="y", reply_to="unknown")
        self.step()
        self.assertEqual(mail.pending(self.state)["pending"], ["incoming"])
        for op in ("redirect", "forged", "badpath", "third"):
            self.assertEqual(self.result(op)["status"], "rejected")
        self.assertFalse(any(a[0] in ("send", "read") for a in self.calls))

    def test_mutated_operation_cannot_send_twice(self):
        self.request("out", "same", subject="S", text="once")
        self.step()
        self.request("out", "same", subject="S", text="changed")
        self.step()
        self.assertEqual(self.result("same")["reason"], "op_id_conflict")
        self.assertEqual(len(self.sent), 1)

    def test_mailbox_cursor_pages_only_unread(self):
        self.inbox = [self.source("letter-" + str(i), i) for i in range(1, 55)]
        for _ in range(4):
            self.step()
        page = mail.pending(self.state)
        self.assertTrue(page["has_more"])
        self.assertEqual(len(page["pending"]), 50)
        self.assertEqual(
            mail.pending(self.state, page["next_cursor"])["pending"],
            ["letter-51", "letter-52", "letter-53", "letter-54"],
        )

    def test_link_and_reserved_name_not_consumed(self):
        with self.assertRaises(ValueError):
            mail.ident("CON", mail.OP)
        hidden = self.base / "outside.json"
        hidden.write_text(
            '{"op_id":"rogue","text":"hello","subject":"s"}', encoding="utf8"
        )
        try:
            (self.share / "out" / "rogue.json").symlink_to(hidden)
        except OSError:
            os.link(hidden, self.share / "out" / "rogue.json")
        self.assertEqual(self.step()["rejected"], 1)
        self.assertEqual(len(self.sent), 0)

    def test_gateway_checks_live_inbox_even_for_stale_snapshot_or_old_pending(self):
        from src.runtime import messages, mail_lifecycle

        (self.root / "config.json").write_text(json.dumps({"device":"LAP","peers":{"WIN":{}}}))
        sender = {"device":"WIN","client":"writer","session":"peer-s"}
        target = {"device":"LAP","client":"paired-folder","session":"dot-root"}
        self.state, self.share = self.base / "lifecycle-state", self.base / "lifecycle-share"
        mail.init(self.state,self.share,self.root,"dot-root","WIN","writer","peer-s",self.call)
        env = {"from":"WIN","to":"LAP","envelope_version":2,"sender_endpoint":sender,"recipient_identity":target,
               "subject":"Topic","text":"body"}
        for ident in ("before","after","archived"):
            messages._deliver(self.root,{**env,"id":ident})
        def recall(ident):
            q = mail_lifecycle.apply(self.root,{"id":ident,"op":"recall","actor":sender},
                                     authenticated_peer="WIN", expected_target=target)
            self.assertEqual(q["status"], "recalled")
        recall("before")
        self.inbox = [self.source(mid,i) for i,mid in enumerate(("before","after","archived"),1)]
        for message in self.inbox:
            message["sender_endpoint"] = sender
            message["recipient_identity"] = target
        self.step()
        self.assertFalse((self.share / "in/before.json").exists())
        path = self.share / "in/after.json"
        self.assertEqual(mail.read_request(path)["text"], "body")
        recall("after")
        self.assertEqual(mail.pending(self.state)["pending"], ["archived"])
        self.request("read","late",message_id="after")
        self.request("out","stale",reply_to="after",subject="Ignored", text="Reply")
        messages._receipt(self.root,{"id":"archived","reader_endpoint":target})
        with messages._database(self.root) as db:
            if "archive_digest" not in {c[1] for c in db.execute("PRAGMA table_info(messages)")}:
                db.execute("ALTER TABLE messages ADD COLUMN archive_digest TEXT")
            db.execute("UPDATE messages SET archive_digest='verified_digest',text='' WHERE id='archived'")
        self.step()
        self.assertEqual(self.result("late")["status"], "recalled")
        self.assertEqual(self.result("stale")["status"], "recalled")
        self.assertFalse(self.sent)
        for name, status in (("after","recalled"), ("archived","archived")):
            marker = mail.read_request(self.share / "in" / (name + ".json"))
            self.assertEqual(marker["status"],status)
            self.assertNotIn("text",marker)
        self.assertEqual(mail.pending(self.state)["pending"],[])

    def test_oversized_inbound_letter_leaves_marker_instead_of_silent_skip(self):
        from src.runtime import messages, mail_lifecycle

        (self.root / "config.json").write_text(json.dumps({"device":"LAP","peers":{"WIN":{}}}))
        sender = {"device":"WIN","client":"writer","session":"peer-s"}
        target = {"device":"LAP","client":"paired-folder","session":"dot-root"}
        self.state, self.share = self.base / "large-state", self.base / "large-share"
        mail.init(self.state,self.share,self.root,"dot-root","WIN","writer","peer-s",self.call)
        # 10,923 CJK characters are 32,769 UTF-8 bytes, one over the cap; "edge" sits exactly on it.
        texts = {"large": "长" * (mail.MAX_BYTES // 3 + 1), "edge": "a" * mail.MAX_BYTES}
        for seq, (mid, text) in enumerate(texts.items(), 1):
            messages._deliver(self.root,{"id":mid,"from":"WIN","to":"LAP","envelope_version":2,"sender_endpoint":sender,
                                         "recipient_identity":target,"subject":"Topic","text":text})
            self.inbox.append({**self.source(mid,seq),"sender_endpoint":sender,"recipient_identity":target,"text":text})
        counts = self.step()
        self.assertEqual((counts["exported"],counts["too_large"],counts["rejected"]), (1,1,0))
        self.assertEqual(json.loads((self.share / "in/edge.json").read_text(encoding="utf8"))["text"], texts["edge"])
        self.assertEqual(mail.read_request(self.share / "in/large.json"),
                         {"id":"large","status":"too_large_for_folder","text_bytes":32769,"max_bytes":32768,
                          "read_with":"xdev msg read large --as-client paired-folder --as-session dot-root"})
        # The host is still woken for it, and the cursor has moved past both letters.
        self.assertEqual(mail.pending(self.state)["pending"], ["large","edge"])
        self.assertEqual(self.step()["too_large"], 0)
        q = mail_lifecycle.apply(self.root,{"id":"large","op":"recall","actor":sender},
                                 authenticated_peer="WIN", expected_target=target)
        self.assertEqual(q["status"], "recalled")
        self.step()
        self.assertEqual(mail.read_request(self.share / "in/large.json")["status"], "recalled")
        self.assertEqual(mail.pending(self.state)["pending"], ["edge"])

    def test_acknowledging_an_oversized_marker_never_records_a_read(self):
        from src.runtime import messages

        (self.root / "config.json").write_text(json.dumps({"device":"LAP","peers":{"WIN":{}}}))
        sender = {"device":"WIN","client":"writer","session":"peer-s"}
        target = {"device":"LAP","client":"paired-folder","session":"dot-root"}
        self.state, self.share = self.base / "ack-state", self.base / "ack-share"
        mail.init(self.state,self.share,self.root,"dot-root","WIN","writer","peer-s",self.call)
        # "wide" is 10,923 CJK characters: under the cap in characters, one byte over it in UTF-8 (the marker's rule).
        texts = {"large": "a" * (mail.MAX_BYTES + 1), "wide": "长" * (mail.MAX_BYTES // 3 + 1), "edge": "a" * mail.MAX_BYTES}
        for seq, (mid, text) in enumerate(texts.items(), 1):
            messages._deliver(self.root,{"id":mid,"from":"WIN","to":"LAP","envelope_version":2,"sender_endpoint":sender,
                                         "recipient_identity":target,"subject":"Topic","text":text})
            self.inbox.append({**self.source(mid,seq),"sender_endpoint":sender,"recipient_identity":target,"text":text})
        self.step()
        for mid in ("large", "wide"):
            self.assertEqual(mail.read_request(self.share / "in" / (mid + ".json"))["status"], "too_large_for_folder")
        self.request("read", "ack-large", message_id="large")
        self.request("read", "ack-wide", message_id="wide")
        self.request("read", "ack-edge", message_id="edge")
        self.step()
        for mid in ("large", "wide"):
            self.assertEqual(self.result("ack-" + mid),
                             {"op_id":"ack-"+mid,"status":"rejected","reason":"too_large_for_folder","message_id":mid})
        self.assertEqual(self.result("ack-edge")["status"], "read")
        # Acknowledging the same marker again under a new operation ID changes nothing either.
        self.request("read", "ack-large-again", message_id="large")
        self.step()
        self.assertEqual(self.result("ack-large-again")["reason"], "too_large_for_folder")
        self.assertEqual([a[1] for a in self.calls if a[0] == "read"], ["edge"])
        with closing(sqlite3.connect(self.state / "mail.sqlite")) as db:
            for mid in ("large", "wide"):
                self.assertEqual(db.execute("SELECT receipt FROM letters WHERE id=?", (mid,)).fetchone(), (0,))
            self.assertEqual(db.execute("SELECT id FROM ops WHERE id LIKE 'ack-%' ORDER BY id").fetchall(), [("ack-edge",)])
        self.assertEqual(mail.pending(self.state)["pending"], ["large", "wide"])

    def test_rejected_request_names_only_static_gateway_reasons(self):
        self.request("out", "blank", subject=" ", text="y")
        self.request("out", "extra", subject="x", text="y", to="arbitrary")
        self.request("out", "badref", subject="x", text="y", reply_to="../../other")
        self.request("control", "badttl", action="availability", state="busy", ttl=0)
        # A lone surrogate fails inside the codec, whose message is not a gateway code.
        (self.share / "out" / "codec.json").write_text(
            json.dumps({"op_id": "codec", "subject": "x", "text": "\ud800"}), encoding="utf8")
        self.step()
        for op, reason in (("blank", "invalid_subject"), ("extra", "invalid_fields"), ("badref", "invalid_identifier"),
                           ("badttl", "invalid_ttl"), ("codec", "invalid_request")):
            self.assertEqual((self.result(op)["status"], self.result(op)["reason"]), ("rejected", reason))
        self.assertFalse(self.sent)

    def isolated_install(self):
        root = self.base / "real-cli"
        root.mkdir()
        if os.name == "nt":
            self.addCleanup(self.remove_fixture_wake_task, root)
        # Runs first (LIFO): the real CLI starts this fixture's own wake worker, which outlives the test.
        self.addCleanup(self.stop_fixture_worker, root)
        repo = Path(__file__).resolve().parents[1]
        (root / "launch.py").write_text(
            "import os,runpy,sys\nfrom pathlib import Path\n"
            "os.environ['XDEV_HOME']=str(Path(__file__).parent)\n"
            f"sys.path.insert(0,{str(repo)!r})\n"
            "runpy.run_module('src.cli.main',run_name='__main__')\n",
            encoding="utf8",
        )
        (root / "config.json").write_text('{"device":"localbox"}', encoding="utf8")
        state, share = self.base / "isolated-state", self.base / "isolated-share"
        mail.init(state, share, root, "room", "localbox", "fixture", "peer-s")
        return root, state, share

    def cleanup_tmp(self):
        # Bounded retry for a handle Windows itself may still hold for a moment (indexer, scanner, a just-exited
        # worker). The live writer that caused WinError 145 is stopped by stop_fixture_worker before this runs.
        import time

        for attempt in range(4):
            try:
                self.tmp.cleanup()
                return
            except OSError as err:
                if attempt == 3 or getattr(err, "winerror", None) not in (5, 32, 145):
                    raise
                time.sleep(0.5 * (attempt + 1))

    def stop_fixture_worker(self, root):
        """Revoke this fixture's wake-worker lease and wait until the worker that held it has exited.

        Root cause of WinError 145 at TemporaryDirectory cleanup (fin4, rounds 3 and 5, 12-15): the real CLI starts a
        wake worker process for root (pending wakes keep it polling for up to 24 h). It renews its lease every
        POLL_SECONDS, and a renewal during rmtree re-created state/wake-recovery.sqlite3 (+ -wal/-shm), so the final
        rmdir(state) found the directory not empty. Only this fixture's own ledger and worker are touched.
        """
        import time
        from src.runtime import wake_worker

        wake_worker.wait_async_launches()
        ledger = wake_worker._ledger_path(root)
        holders = {}
        if ledger.is_file():
            with closing(sqlite3.connect(ledger.resolve().as_uri() + "?mode=rw", uri=True, timeout=10)) as db, db:
                names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "worker_lease" in names:
                    holders.update((pid, None) for (pid,) in db.execute("SELECT pid FROM worker_lease WHERE pid>0"))
                    # The worker's next renewal finds no lease and it exits without another write.
                    db.execute("DELETE FROM worker_lease")
                if "worker_process" in names:
                    holders.update(db.execute("SELECT pid, birth FROM worker_process WHERE pid>0").fetchall())
        deadline = time.monotonic() + wake_worker.POLL_SECONDS + 15
        for pid, birth in holders.items():
            while time.monotonic() < deadline:
                now_birth = wake_worker._process_birth(pid)
                if not now_birth or (birth and now_birth != birth):
                    break  # exited (or the PID now names another process)
                time.sleep(0.2)
        self.assertLess(time.monotonic(), deadline, f"fixture wake worker still running: {holders}")

    def remove_fixture_wake_task(self, root):
        from src.runtime import jobs, wake_worker

        self.assertEqual(root.resolve(), (self.base / "real-cli").resolve())
        task = jobs._ps_literal(wake_worker._task_name(root))
        args = jobs._ps_literal(subprocess.list2cmdline(wake_worker._task_arguments(root)))
        exe = jobs._ps_literal(Path(sys.executable).with_name("pythonw.exe"))
        # A failed assertion can leave the synthetic receiver asleep. Retire only this fixture's
        # registration, before TemporaryDirectory removes its files, and verify deletion.
        jobs._scheduler(
            f"$name={task}; $argsExpected={args}; $exeExpected={exe}; "
            "$service=New-Object -ComObject Schedule.Service; $service.Connect(); $folder=$service.GetFolder('\\'); "
            "function FindTask { try { $folder.GetTask($name) } catch { "
            "if ($_.Exception.HResult -ne -2147024894) { throw } } }; "
            "$t=FindTask; if ($null -eq $t) { return }; $actions=$t.Definition.Actions; "
            "if ($actions.Count -ne 1 -or $actions.Item(1).Arguments -cne $argsExpected -or "
            "$actions.Item(1).Path -ine $exeExpected) { throw 'Synthetic task identity mismatch' }; "
            "if ($t.State -in 2,4) { $t.Stop(0) }; $folder.DeleteTask($name,0); "
            "if ($null -ne (FindTask)) { throw 'Synthetic task still registered' }"
        )

    def test_real_control_slot_upgrade_and_daily_status_without_a_new_binding(self):
        from src.runtime import messages

        root, state, share = self.isolated_install()
        (share / "control").rmdir()
        mail.step(state)
        self.assertTrue((share / "control").is_dir())
        actor = {"device":"localbox","client":"fixture","session":"peer-s"}
        target = {"device":"localbox","client":"paired-folder","session":"room"}
        messages._deliver(root,{"id":"letter","from":"localbox","to":"localbox","text":"private source",
            "envelope_version":2,"sender_endpoint":actor,"recipient_identity":target,"communication_intent":"invite"})
        def write(slot, name, **fields):
            mail.put(share / slot / (name + ".json"), {"op_id":name,**fields})
        def read(name):
            return mail.read_request(share / "results" / (name + ".json"))
        write("read","seen",message_id="letter")
        write("control","declared",action="availability",state="busy",ttl=120,reason="Editing a draft")
        write("control","done",action="report",message_id="letter",work_state="completed",reply_intent="no_reply")
        mail.step(state)
        self.assertEqual(read("declared")["status"], "declared")
        self.assertEqual(read("done")["observation"]["work_state"], "completed")
        self.assertEqual(read("done")["observation"]["reply_intent"], "no_reply")
        old = read("declared")
        write("control","prepare",action="prepare")
        write("control","peer",action="preflight")
        write("control","check",action="status",message_id="letter")
        mail.step(state)
        self.assertEqual(read("check")["observation"]["communication_intent"],"invite")
        own = read("prepare")["observation"]["preflight"]
        other = read("peer")["observation"]["preflight"]
        self.assertEqual(own["declaration"]["state"], "busy")
        self.assertNotEqual((other.get("declaration") or {}).get("state"), "busy")
        self.assertNotIn("private source",str(read("check")))
        self.assertEqual(read("declared"),old)

    def test_control_restricts_actor_recipient_arguments_and_ambiguous_replay(self):
        self.inbox = [self.source("enrolled")]
        self.request("control","stranger", action="status",message_id="not-in-this-inbox")
        self.request("control","spoof",action="availability",state="busy",as_session="someone-else")
        self.request("control","change",action="preflight",to="other-device")
        self.request("control","fakecall",action="exec",cmd="arbitrary")
        self.request("control","spoof-author",action="recall",message_id="enrolled")
        self.request("control","uncertain",action="availability",state="maintenance",ttl=15)
        attempts = []
        def mocked(cfg,args):
            if args[0] == "availability":
                attempts.append(args)
                raise subprocess.TimeoutExpired("xdev",1)
            return self.call(cfg,args)
        mail.step(self.state,mocked)
        mail.step(self.state,mocked)
        for name in ("stranger","spoof","change","fakecall","spoof-author"):
            self.assertEqual(self.result(name)["status"], "rejected")
        self.assertEqual(self.result("uncertain")["status"], "unknown")
        self.assertEqual(len(attempts),1)
        self.assertEqual(attempts[0][-4:],["--as-client","paired-folder","--as-session","dot-root"])

    def test_real_local_cli_delivers_to_unbound_folder_and_links_reverse_mail(self):
        # One temporary xdev device hosts both fake participants. No network or live chats.
        root, state, share = self.isolated_install()
        cfg = {"root": str(root)}
        posted = mail.run_cli(
            cfg,
            [
                "send",
                "--transport",
                "direct",
                "--to",
                "localbox",
                "--client",
                "paired-folder",
                "--session",
                "room",
                "--from-client",
                "fixture",
                "--from-session",
                "peer-s",
                "--return-client",
                "fixture",
                "--return-session",
                "peer-s",
                "--id",
                "real-letter",
                "--subject=Short",
                "--text=Hidden",
            ],
        )
        self.assertEqual(posted.get("inbox_status"), "received", str(posted)[:500])
        mail.step(state)
        self.assertEqual(mail.pending(state)["pending"], ["real-letter"])
        mail.put(
            share / "read" / "seen.json", {"op_id": "seen", "message_id": "real-letter"}
        )
        mail.put(
            share / "out" / "answer.json",
            {
                "op_id": "answer",
                "reply_to": "real-letter",
                "subject": "Re",
                "text": "Exact",
            },
        )
        mail.put(
            share / "out" / "independent.json",
            {"op_id": "independent", "subject": "Second", "text": "Independent"},
        )
        mail.step(state)
        self.assertEqual(
            mail.read_request(share / "results" / "seen.json")["status"], "read"
        )
        self.assertEqual(mail.pending(state)["pending"], [])
        for op, parent in (("answer", "real-letter"), ("independent", None)):
            receipt = mail.read_request(share / "results" / (op + ".json"))
            self.assertEqual(receipt["status"], "mailbox_received", str(receipt))
            letter = mail.run_cli(
                cfg,
                [
                    "wait",
                    "--to-client",
                    "fixture",
                    "--to-session",
                    "peer-s",
                    "--id",
                    receipt["message_id"],
                    "--timeout",
                    "0",
                ],
            )["message"]
            self.assertEqual(letter["reply_to"], parent)
            self.assertEqual(letter["sender_endpoint"]["client"], "paired-folder")


if __name__ == "__main__":
    unittest.main()
