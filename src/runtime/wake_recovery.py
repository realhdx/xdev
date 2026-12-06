"""Recover a definitely missed native wake on the receiving device, using the original letter."""

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from src.adapters import delivery_contract, sessions
from src.runtime import messages, outbox, session_relay, transport


WINDOW = 24 * 60 * 60
ROUTES = {"local", "ssh-mail", "github", "relay", "sqs"}
REJECTIONS = {"requires_activation", "requires_receiver_binding", "deferred_in_inbox"}
ENVELOPE = ("id", "from", "to", "text", "subject", "kind", "reply_to", "envelope_version",
            "sender_endpoint", "sender_identity_source", "recipient_identity", "recipient_endpoint",
            "reply_endpoint", "letter_attachment", "group", "communication_intent")


def _path(root):
    return Path(root) / "state" / "wake-recovery.sqlite3"


def _open(root):
    db = sqlite3.connect(_path(root), timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS wakes(
        id TEXT PRIMARY KEY, route TEXT NOT NULL, peer TEXT NOT NULL, notice TEXT NOT NULL,
        state TEXT NOT NULL, due REAL NOT NULL, expires REAL NOT NULL, probes INTEGER NOT NULL DEFAULT 0,
        result TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS due_wakes ON wakes(route, state, due)")
    return db


def _result(identifier, status, **fields):
    return {"id": identifier, "status": status, "scheduled": status == "pending", **fields}


def _stored(root, notice, route, peer):
    """Inspect the recipient's committed immutable envelope. This does not record a reader."""
    identifier = notice["id"]
    item = messages.handle(root, "wait", {"id": identifier, "timeout": 0}).get("message")
    if not item or item.get("content_archived") or item.get("withdrawn_at"):
        return None, "no_live_letter"
    if item.get("kind") not in ("message", "reply") or item.get("communication_intent") in ("inform", "invite"):
        return None, "no_recovery_requested"
    endpoint = item.get("recipient_endpoint")
    author = item.get("sender_endpoint")
    devices = transport.directory(root)
    if (not endpoint or not author or item.get("recipient_endpoint_source") != "envelope"
            or not devices.same(item["to"], devices.node) or not devices.same(author["device"], item["from"])
            or (route != "local" and (peer is None or devices.same(peer, devices.node)))
            or (peer is not None and not devices.same(peer, item["from"]))):
        return None, "address_unverified"
    envelope = {key: item[key] for key in ENVELOPE if item.get(key) is not None}
    session_relay._validate(root, envelope, notice)
    if item.get("read_at") and messages.matches_participant(item.get("read_by_endpoint"),
                                                          item["recipient_identity"], exact=True, root=root):
        return None, "already_read"
    if route != "local" and item["kind"] == "reply" and not outbox.permits_reply(root, envelope):
        return None, "unverified_reply_origin"
    with messages._database(root) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mail_observations'").fetchone():
            work = db.execute("SELECT work,intent FROM mail_observations WHERE id=?", (identifier,)).fetchone()
            if work and (work[0] in {"in_progress", "blocked", "completed"} or work[1] in {"will_reply", "no_reply"}):
                return None, "recipient_reported"
    return item, None


def _mode(item, notice):
    return delivery_contract.select_delivery(sessions.descriptor(notice["client"]), notice.get("steer", False),
                                             item["recipient_endpoint"].get("delivery") == "queue", notice.get("idle_only", False))


def _receipt(native, notice, mode):
    return (native.get("delivery_receipt")
            or delivery_contract.acceptance(native, mode, sessions.descriptor(notice["client"])))


def _rejected(native, mode, scope):
    status = native.get("status")
    if (scope != "unknown" or status not in REJECTIONS or native.get("outcome") == "unknown"
            or any(native.get(key) is True for key in ("session_accepted", "original_accepted", "current_turn_accepted",
                                                       "submitted", "send_attempted", "native_write_confirmed"))):
        return False
    return mode == "idle_only" if status == "deferred_in_inbox" else native.get("ok") is not True


def _now():
    return time.time()


def _legacy_admission(root, row, identifier, source):
    """Consult pre-upgrade journals only to suppress a wake, never to grant one."""
    from src.adapters import mail_arrival
    if mail_arrival.host_accepted(root, row["seq"], identifier, row["received_at"]):
        return "accepted"
    # Each entry point may already hold a provisional slot in its own earlier journal.
    if source != "relay":
        relay = Path(root) / "state/session-relay.sqlite3"
        if relay.is_file():
            with closing(sqlite3.connect(relay.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='notices'").fetchone():
                    saved = db.execute("SELECT result FROM notices WHERE id=?", (identifier,)).fetchone()
                    if saved:
                        data = json.loads(saved[0])
                        if data.get("settle_until", 0) > time.time():
                            return "reserved"
                        receipt = data.get("delivery_receipt") or {}
                        outcome = native_admission_state(data, receipt.get("requested_mode"), receipt.get("scope", "unknown"))
                        if outcome != "not_submitted":
                            return outcome
    if source != "recovery" and _path(root).is_file():
        with closing(sqlite3.connect(_path(root).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='wakes'").fetchone():
                old = db.execute("SELECT state,due FROM wakes WHERE id=?", (identifier,)).fetchone()
                if old and old[0] == "wake_accepted":
                    return "accepted"
                if old and old[0] in {"claimed", "suppressed", "wake_unconfirmed"}:
                    return "reserved" if old[0] == "claimed" and old[1] + 120 > time.time() else "unknown"
    if source != "github":
        journal = Path(root) / "state/github-mail.sqlite3"
        if journal.is_file():
            with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='host_arrivals'").fetchone():
                    if db.execute("SELECT 1 FROM host_arrivals WHERE seq=? AND state IN ('accepted','unknown')",
                                  (row["seq"],)).fetchone():
                        # Old hosts did not retain an exact message ID for all acknowledgements.
                        return "unknown"
    return None


def reserve_admission(root, identifier, *, source="relay"):
    """Reserve one host invocation across all authorized routes for this committed inbox row."""
    with messages._database(root) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS host_admissions(
            seq INTEGER PRIMARY KEY, token TEXT NOT NULL, state TEXT NOT NULL, started REAL NOT NULL,
            placement TEXT)""")
        row = db.execute("SELECT seq,received_at,withdrawn_at,archive_digest,kind FROM messages WHERE id=?",
                         (identifier,)).fetchone()
        if not row or row["withdrawn_at"] or row["archive_digest"] or row["kind"] == "receipt":
            return None, "unknown"
        prior = db.execute("SELECT state,started FROM host_admissions WHERE seq=?", (row["seq"],)).fetchone()
        if prior:
            # A crashed or unreachable writer may already have started a turn. Never steal its claim.
            state = prior["state"]
            if state == "reserved" and prior["started"] + 120 <= time.time():
                state = "unknown"
            return None, state
        legacy = _legacy_admission(root, row, identifier, source)
        if legacy:
            return None, legacy
        token = uuid4().hex
        db.execute("INSERT INTO host_admissions(seq,token,state,started) VALUES (?,?,?,?)",
                   (row["seq"], token, "reserved", time.time()))
        return token, "reserved"


def finish_admission(root, identifier, token, status, *, scope="original_session"):
    """Only the owning invocation can release a definite non-write or record a final outcome."""
    if (status not in {"not_submitted", "unknown", "accepted"}
            or (status == "accepted" and scope not in {"original_session", "current_turn", "next_turn"})):
        raise ValueError("Unknown host admission outcome")
    with messages._database(root) as db, db:
        owned = " WHERE seq=(SELECT seq FROM messages WHERE id=?) AND token=? AND state='reserved'"
        if status == "not_submitted":
            db.execute("DELETE FROM host_admissions" + owned, (identifier, token))
        else:
            db.execute("UPDATE host_admissions SET state=?,placement=?" + owned,
                       (status, scope if status == "accepted" else None, identifier, token))


def native_admission_state(native, mode, scope):
    if scope in {"current_turn", "next_turn", "original_session"}:
        return "accepted"
    return "not_submitted" if _rejected(native, mode, scope) else "unknown"


def remember(root, notice, native, *, route, peer=None, admission_conflict=False):
    """Observe an existing native attempt after route authorization. Never initiate delivery here."""
    identifier = notice.get("id") if isinstance(notice, dict) else None
    if not identifier or route not in ROUTES or not isinstance(native, dict):
        return _result(identifier, "unverified")
    try:
        item, stop = _stored(root, notice, route, peer)
        if stop:
            return _result(identifier, stop)
        expires = datetime.fromisoformat(item["received_at"]).timestamp() + WINDOW
        now = _now()
        if expires <= now:
            return _result(identifier, "expired")
        mode = _mode(item, notice)
        scope = _receipt(native, notice, mode)["scope"]
        # Our own public gate declined this branch before any host write. The other
        # branch must first record a definite non-submission before this one may act.
        conflict = admission_conflict is True and native == {"status": "native_not_attempted_conflict", "submitted": False}
        state = "pending" if conflict or _rejected(native, mode, scope) else "suppressed"
        with closing(_open(root)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM wakes WHERE expires<=?", (now,))
            db.execute("INSERT OR IGNORE INTO wakes(id,route,peer,notice,state,due,expires) VALUES (?,?,?,?,?,?,?)",
                       (identifier, route, item["from"], json.dumps(notice, sort_keys=True), state, now, expires))
            # Positive or ambiguous admission evidence from ANY authorized route closes an older miss.
            if state == "suppressed":
                db.execute("UPDATE wakes SET state=? WHERE id=? AND state IN ('pending','claimed')", (state, identifier))
            row = db.execute("SELECT state FROM wakes WHERE id=?", (identifier,)).fetchone()
        return _result(identifier, row["state"])
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return _result(identifier, "unverified")


def _ready(root, notice, *, item=None):
    """Can the authorized adapter attempt this exact address? Its native result proves placement."""
    client, session = notice["client"], notice["session"]
    if client == "codex":
        from src.adapters import codex_receiver
        with codex_receiver._database(root) as db:
            return bool(codex_receiver._select_host(db, session).get("binding"))
    if client in ("claude-channel", "codebuddy-channel"):
        from src.adapters import official_channel
        app = sessions.descriptor(client)["physical_client"]
        return bool(official_channel._available_receiver(root, official_channel._base(root, app), app, session))
    if client == "claude":
        from src.adapters import claude
        profile = notice.get("claude_home")
        if item is None and notice.get("id") and not profile:
            item = messages.handle(root, "wait", {"id": notice["id"], "timeout": 0}).get("message")
        queue = claude.channel_eligible(item, session, profile)
        return claude.route_readiness(root, session, profile, allow_queue=queue,
                                     in_delivery_process=True)["state"] == "ready"
    if client == "workbuddy":
        from src.adapters import workbuddy
        return workbuddy.receiver_ready(root, session)
    if client == "opencode" and notice.get("idle_only"):
        from src.adapters import opencode
        active = opencode._active_sessions(opencode._cli())
        return active is not None and session not in active
    if client not in sessions.ADAPTERS:
        from src.adapters import portable, host_catalog
        # A user-configured receiver is allowed to resolve/restore the supplied session during
        # native submission. portable.submit requires a matching notice ID, client and session.
        if portable.explicit(root, client, session) is not None:
            return True
        return host_catalog.discover(root, client, session)[1] is not None
    found = sessions.discover(root, client, session)
    if client == "dsh" and found.get("status") == "requires_activation" and found.get("session") == session:
        from src.adapters import dsh
        # DSH's resolve_original restores an authorized, persisted original before submission.
        return dsh.receiver_binding(root, session).get("bound") is True
    return (found.get("ok") is True and found.get("session") == session and found.get("status") == "ready"
            and (not notice.get("idle_only") or found.get("running") is False))


def _due(root, *, route=None, peer=None, identifier=None, limit=1):
    if not _path(root).is_file():
        return []
    clauses, values = ["state='pending'"], []
    for field, value in (("route", route), ("peer", peer), ("id", identifier)):
        if value is not None:
            clauses.append(field + "=?")
            values.append(value)
    with closing(_open(root)) as db:
        return db.execute("SELECT * FROM wakes WHERE " + " AND ".join(clauses)
                          + " AND due<=? ORDER BY due,id LIMIT ?", (*values, _now(), limit)).fetchall()


def next_due(root, *, routes=None):
    if not _path(root).is_file():
        return None
    allowed = sorted(ROUTES if routes is None else ROUTES.intersection(routes))
    if not allowed:
        return None
    marks = ",".join("?" for _ in allowed)
    with closing(sqlite3.connect(_path(root).resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wakes'").fetchone():
            return None
        return db.execute(f"SELECT min(due) FROM wakes WHERE state='pending' AND route IN ({marks})", allowed).fetchone()[0]


def observation(root, identifier):
    """Body-free observed placement. Caller verifies sender/recipient before exposing it."""
    inbox = Path(root) / "state/messages.sqlite3"
    if inbox.is_file():
        with closing(sqlite3.connect(inbox.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='host_admissions'").fetchone():
                row = db.execute("SELECT a.placement FROM host_admissions a JOIN messages m ON m.seq=a.seq "
                                 "WHERE m.id=? AND a.state='accepted'", (identifier,)).fetchone()
                if row and row[0] in {"original_session", "current_turn", "next_turn"}:
                    return {"placement": row[0]}
    if not _path(root).is_file():
        return {}
    with closing(sqlite3.connect(_path(root).resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wakes'").fetchone():
            return {}
        row = db.execute("SELECT result FROM wakes WHERE id=? AND state='wake_accepted'", (identifier,)).fetchone()
    if row:
        scope = json.loads(row[0])["delivery_receipt"]["scope"]
        if scope in {"current_turn", "next_turn", "original_session"}:
            return {"placement": scope}
    return {}


def schedule(root, identifier, *, route):
    """Read-only, body-free retry row for one letter on this device, or None.

    None stays unknown: expired rows are deleted, and older processes did not keep them.
    The caller verifies that the asking chat wrote this letter before exposing the row.
    """
    try:
        path = _path(root)
        if not path.is_file():
            return None
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wakes'").fetchone():
                return None
            row = db.execute("SELECT state,due,expires FROM wakes WHERE id=? AND route=?", (identifier, route)).fetchone()
        if row is None:
            return None
        return {"state": row[0], "due_at": datetime.fromtimestamp(row[1], timezone.utc).isoformat(timespec="milliseconds"),
                "until": datetime.fromtimestamp(row[2], timezone.utc).isoformat(timespec="milliseconds")}
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
        # A failed diagnostic lookup must not invalidate the existing mailbox receipt.
        return {"state": "unverified"}


def _recover(root, row, allows):
    identifier, route, peer = row["id"], row["route"], row["peer"]
    notice = json.loads(row["notice"])
    now = _now()
    status = "expired" if row["expires"] <= now else None
    item = None
    if not status:
        item, status = _stored(root, notice, route, peer)
    ready = False
    if item is not None:
        # Match the side effects of the original route under its *current* policy.
        if route == "local" or (allows is not None and allows(peer, item["recipient_endpoint"])):
            try:
                ready = _ready(root, notice, item=item)
            except (OSError, ValueError, RuntimeError, TimeoutError):
                ready = False
    if ready:
        # Probing can take time; re-check read/recall and the route immediately before reserving.
        item, status = _stored(root, notice, route, peer)
        ready = bool(item) and (route == "local" or allows(peer, item["recipient_endpoint"]))
    with closing(_open(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if status:
            db.execute("UPDATE wakes SET state=? WHERE id=? AND state='pending'", (status, identifier))
            return _result(identifier, status)
        if not ready:
            delay = min(300, 5 * 2 ** min(row["probes"], 6))
            db.execute("UPDATE wakes SET due=?,probes=probes+1 WHERE id=? AND state='pending' AND probes=?",
                       (min(row["expires"], now + delay), identifier, row["probes"]))
            current = db.execute("SELECT state FROM wakes WHERE id=?", (identifier,)).fetchone()
            return _result(identifier, current["state"] if current else "expired")
        claimed = db.execute("UPDATE wakes SET state='claimed' WHERE id=? AND state='pending'", (identifier,)).rowcount
        if not claimed:
            return _result(identifier, "already_reserved")
    # A crash past this commit has an unknown outcome. No second submit or takeover is allowed.
    try:
        mode = _mode(item, notice)
        native_notice = dict(notice)
        descriptor = sessions.descriptor(notice["client"])
        if mode == "send_now" and descriptor.get("native_send_now_flag") == "steer":
            native_notice["steer"] = True
        if mode == "queue" and descriptor.get("force_queue_option"):
            native_notice["force_queue"] = True
        token, admission = reserve_admission(root, identifier, source="recovery")
        if token:
            item, stop = _stored(root, notice, route, peer)
            if not stop and route != "local" and not allows(peer, item["recipient_endpoint"]):
                stop = "authorization_revoked"
            if not stop and row["expires"] <= _now():
                stop = "expired"
            if stop:
                finish_admission(root, identifier, token, "not_submitted")
                with closing(_open(root)) as db, db:
                    db.execute("UPDATE wakes SET state=? WHERE id=? AND state='claimed'",
                               (stop, identifier))
                return _result(identifier, stop)
            try:
                native = sessions.notify(root, native_notice)
            except Exception:
                finish_admission(root, identifier, token, "unknown")
                raise
            receipt = _receipt(native, notice, mode)
            scope = receipt["scope"]
            admission = native_admission_state(native, mode, scope)
            finish_admission(root, identifier, token, admission, scope=scope)
            native_status = native.get("status", "unknown")
        else:
            scope = observation(root, identifier).get("placement", "original_session") if admission == "accepted" else "unknown"
            native_status = "other_route_" + admission
        status = {"accepted": "wake_accepted", "not_submitted": "pending",
                  "reserved": "pending", "unknown": "wake_unconfirmed"}[admission]
        result = _result(identifier, status, native={"status": native_status},
                         delivery_receipt={"scope": scope, "requested_mode": mode})
        if token and native.get("recipe_state") == "history_unavailable":
            result["recipe_state"] = "history_unavailable"
    except Exception:
        result = _result(identifier, "wake_unconfirmed")
    with closing(_open(root)) as db, db:
        if result["scheduled"]:
            # An exact, definite before-admission refusal can be revisited. A write or timeout cannot.
            delay = min(300, 5 * 2 ** min(row["probes"], 6))
            updated = db.execute("UPDATE wakes SET state='pending',due=?,probes=probes+1,result=NULL WHERE id=? AND state='claimed'",
                                 (min(row["expires"], _now() + delay), identifier)).rowcount
            if not updated:
                return _result(identifier, "suppressed")
        else:
            db.execute("UPDATE wakes SET state=?,result=? WHERE id=? AND state='claimed'",
                       (result["status"], json.dumps(result), identifier))
    return result


def recover(root, identifier, *, route, peer=None, allows=None):
    """Advance a previously recorded native miss for this route; no externally supplied address or mode."""
    rows = _due(root, route=route, peer=peer, identifier=identifier)
    if rows:
        return _recover(root, rows[0], allows)
    if _path(root).is_file():
        with closing(_open(root)) as db:
            row = db.execute("SELECT * FROM wakes WHERE id=? AND route=?", (identifier, route)).fetchone()
        if row and (peer is None or row["peer"] == peer):
            return json.loads(row["result"]) if row["result"] else _result(identifier, row["state"])
    return _result(identifier, "not_tracked")


def tick(root, *, route, peer=None, allows=None, limit=8):
    items = []
    for row in _due(root, route=route, peer=peer, limit=max(0, min(limit, 64))):
        try:
            result = _recover(root, row, allows)
        except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error):
            # Isolate bad input or unavailable local state; leave other letters runnable.
            with closing(_open(root)) as db, db:
                db.execute("UPDATE wakes SET due=? WHERE id=? AND state='pending'",
                           (min(row["expires"], _now() + 60), row["id"]))
            result = _result(row["id"], "pending", reason="observation_unavailable")
        items.append(result)
    return {"processed": len(items), "items": items}
