"""First-party chat presence and the sender's own body-free correspondence observations."""

from contextlib import closing, ExitStack
from datetime import datetime, timedelta, timezone
from itertools import chain
import importlib
import json
from pathlib import Path
import re
import sqlite3
import time

from src.adapters import recipe_guidance, sessions
from src.runtime import messages, outbox, transport


INTENTS = ("inform", "invite", "request_reply", "request_action")
STATES = ("available", "busy", "maintenance", "quota_limited", "unknown")
PRIOR_GRACE_SECONDS = 120
SCHEMA = """
CREATE TABLE IF NOT EXISTS presence(address TEXT PRIMARY KEY, state TEXT, note TEXT, observed TEXT, expires TEXT);
CREATE TABLE IF NOT EXISTS observations(address TEXT PRIMARY KEY, evidence TEXT);
CREATE TABLE IF NOT EXISTS dispatches(id TEXT PRIMARY KEY, author TEXT, recipient TEXT, peer TEXT,
  intent TEXT, issued TEXT, submitted TEXT, recorded TEXT, parent TEXT);
CREATE TABLE IF NOT EXISTS reply_dispatches(id TEXT PRIMARY KEY, confirmed_at TEXT);
CREATE INDEX IF NOT EXISTS dispatch_parent ON dispatches(parent) WHERE parent IS NOT NULL;
CREATE TABLE IF NOT EXISTS letter_evidence(id TEXT, author TEXT, recipient TEXT, received TEXT,
  read_at TEXT, withdrawn TEXT, reply_json TEXT, PRIMARY KEY(id,author,recipient));
CREATE TABLE IF NOT EXISTS letter_admissions(id TEXT, author TEXT, recipient TEXT, placement TEXT NOT NULL,
  PRIMARY KEY(id,author,recipient));
CREATE TABLE IF NOT EXISTS prior_chat_letters(id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS prior_explicit_letters(id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS prior_hint_throttle(scope_key TEXT PRIMARY KEY, last_emitted_at TEXT);
CREATE INDEX IF NOT EXISTS dispatch_pair ON dispatches(author,recipient,issued DESC);
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def database(root):
    path = Path(root) / "state"
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    db = sqlite3.connect(path / "mail-contact.sqlite3", timeout=5)
    try:
        db.row_factory = sqlite3.Row
        db.executescript(SCHEMA)
        return db
    except BaseException:
        db.close()
        raise


def _ro_database(root, *, timeout=0.2):
    path = Path(root) / "state" / "mail-contact.sqlite3"
    if not path.is_file():
        return None
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout)
    db.row_factory = sqlite3.Row
    return db


def identity(root, endpoint):
    if not endpoint:
        return None
    value = messages.normalize_participant(endpoint)
    return {**value, "device": transport.directory(root).identity_key(value["device"])}


def address_key(root, endpoint):
    value = identity(root, endpoint)
    if value:
        value = {k: messages.profile_key(v) if k in {"codex_home", "claude_home"} else v for k, v in value.items()}
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def report_presence(root, actor, state, ttl, reason=None):
    if not actor or not transport.directory(root).same(actor["device"], transport.node(root)):
        raise ValueError("Availability requires the reporting local chat.")
    if state not in STATES or not 1 <= ttl <= 86400 or (reason is not None and len(reason) > 256):
        raise ValueError("Use a known state, 1–86400 seconds and a reason of at most 256 characters.")
    stamp = datetime.now(timezone.utc)
    entered = stamp.isoformat(timespec="milliseconds")
    expires = (stamp + timedelta(seconds=ttl)).isoformat(timespec="milliseconds")
    with closing(database(root)) as db, db:
        db.execute("INSERT OR REPLACE INTO presence VALUES(?,?,?,?,?)",
                   (address_key(root, actor), state, reason, entered, expires))
    return {"ok": True, "status": "declared", "state": state, "source": "recipient_declaration",
            "observed_at": entered, "expires_at": expires}


def _adapter_has_readiness_hook(client):
    spec = sessions.ADAPTERS.get(client)
    if not spec:
        return False
    adapter = importlib.import_module(spec["module"])
    return callable(getattr(adapter, "readiness", None))


def local_probe(root, target):
    if not transport.directory(root).same(target["device"], transport.node(root)):
        raise ValueError("Inspect a chat on its own host.")
    result = {"source": "local_host", "observed_at": now(), "host_state": "unknown",
              "adapter_state": "unverified", "model_calls": 0}
    result["host_xdev_version"] = json.loads((Path(__file__).parents[1] / "product.json").read_text(
        encoding="utf-8"))["version"]
    client = target["client"]
    session = target["session"]
    profile = target.get("codex_home") or target.get("claude_home")
    try:
        if client not in ("dsh", "antigravity") and _adapter_has_readiness_hook(client):
            from src.runtime import wake_recovery
            spec = sessions.descriptor(client)
            allow_queue = (target.get("delivery") == "queue"
                           if "delivery" in target
                           else "queue" in spec.get("delivery_options", ()))
            probe = sessions.readiness(root, client, session, profile,
                                       allow_queue=allow_queue, describe_local=True)
            p_state = probe["state"]
            if p_state == "ready":
                result["adapter_state"] = "ready"
                if probe.get("resolution"):
                    result["adapter_resolution"] = probe["resolution"]
            elif p_state == "not_ready":
                result["adapter_state"] = "not_ready"
                result["adapter_status"] = probe["status"]
                mapped_static = wake_recovery.classify_readiness_probe(
                    root, client, session, profile, probe, allow_queue=allow_queue
                )
                reason_out = mapped_static if (mapped_static == "file_hook_recipe_retired") else probe.get("reason")
                if reason_out:
                    result["adapter_reason"] = reason_out
                result["adapter_static"] = bool(mapped_static)
            elif p_state == "ambiguous":
                result["adapter_state"] = "binding_unverified"
                mapped_static = wake_recovery.classify_readiness_probe(
                    root, client, session, profile, probe, allow_queue=allow_queue
                )
                reason_out = mapped_static or probe.get("reason")
                if reason_out:
                    result["adapter_reason"] = reason_out
                result["adapter_static"] = bool(mapped_static)
            elif p_state == "incomplete":
                result["adapter_state"] = "readiness_incomplete"
                if probe.get("reason"):
                    result["adapter_reason"] = probe["reason"]
                result["adapter_static"] = False
            else:
                result["adapter_state"] = "unverified"
            if not profile and client in ("dsh", "antigravity"):
                observation = sessions.discover(root, client, session)
                if observation.get("active") is True and type(observation.get("running")) is bool:
                    result["host_state"] = "busy" if observation["running"] else "idle"
        elif profile:
            # A profile-agnostic host check cannot verify the selected profile.
            result["adapter_state"] = "profile_probe_unavailable"
        else:
            observation = sessions.discover(root, client, session)
            result["adapter_state"] = observation.get("status", "unknown")
            if observation.get("active") is True and type(observation.get("running")) is bool:
                result["host_state"] = "busy" if observation["running"] else "idle"
    except (OSError, RuntimeError, ValueError):
        result["adapter_state"] = "probe_unavailable"
    row = None
    ro_db = _ro_database(root)
    if ro_db is not None:
        try:
            with closing(ro_db):
                if ro_db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='presence'").fetchone():
                    row = ro_db.execute("SELECT * FROM presence WHERE address=?", (address_key(root, target),)).fetchone()
        except sqlite3.Error:
            row = None
    if row:
        result["declaration"] = {"state": row["state"], "source": "recipient_declaration",
                                 "reason": row["note"], "observed_at": row["observed"], "expires_at": row["expires"]}
    return result


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.tzinfo is not None else None
    except ValueError:
        return None


def _sanitize_refresh(refresh, earliest_sample):
    fields = ("source", "observed_at", "host_state", "adapter_state", "adapter_status", "host_xdev_version",
              "adapter_reason", "adapter_resolution")
    latest = {field: refresh[field] for field in fields if isinstance(refresh.get(field), str)}
    if type(refresh.get("adapter_static")) is bool:
        latest["adapter_static"] = refresh["adapter_static"]
    bound = _timestamp(earliest_sample)
    if bound:
        latest["sample_window_start"] = bound.isoformat()
    declaration = refresh.get("declaration")
    if isinstance(declaration, dict) and declaration.get("state") in STATES:
        d_fields = ("state", "source", "reason", "observed_at", "expires_at")
        latest["declaration"] = {k: declaration[k] for k in d_fields if isinstance(declaration.get(k), str)}
    return latest, bound


def cached(root, target, *, actor=None, refresh=None, earliest_sample=None, persist=True):
    if target is None:
        return {"status": "device_mailbox", "host_state": "unknown", "model_calls": 0}
    key = json.dumps([address_key(root, actor), address_key(root, target)])
    valid_refresh = isinstance(refresh, dict) and refresh.get("source") == "local_host" and _timestamp(refresh.get("observed_at"))
    row = None
    if valid_refresh and not persist:
        latest, _ = _sanitize_refresh(refresh, earliest_sample)
        result = dict(latest)
        has_row = True
    elif valid_refresh and persist:
        with closing(database(root)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            latest, bound = _sanitize_refresh(refresh, earliest_sample)
            previous = db.execute("SELECT evidence FROM observations WHERE address=?", (key,)).fetchone()
            old_bound = _timestamp(json.loads(previous[0]).get("sample_window_start")) if previous else None
            if not old_bound or (bound and bound >= old_bound):
                db.execute("INSERT OR REPLACE INTO observations VALUES(?,?)", (key, json.dumps(latest)))
            row = db.execute("SELECT evidence FROM observations WHERE address=?", (key,)).fetchone()
        result = json.loads(row[0]) if row else {}
        has_row = bool(row)
    else:
        ro_db = _ro_database(root)
        if ro_db is not None:
            try:
                with closing(ro_db):
                    if ro_db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='observations'").fetchone():
                        row = ro_db.execute("SELECT evidence FROM observations WHERE address=?", (key,)).fetchone()
            except sqlite3.Error:
                row = None
        result = json.loads(row[0]) if row else {}
        has_row = bool(row)
    reference = datetime.now(timezone.utc)
    source_stamp = _timestamp(result.get("observed_at"))
    window_start = _timestamp(result.get("sample_window_start"))
    stamp = window_start
    if stamp is None and source_stamp:
        directory = transport.directory(root)
        if directory.same(target["device"], directory.node):
            stamp = source_stamp
    age = (reference - stamp).total_seconds() if stamp else None
    reported = result.get("declaration")
    if reported:
        expires = _timestamp(reported.get("expires_at"))
        if window_start and source_stamp and expires:
            # Both timestamps came from the peer's clock. Compare the remaining validity
            # to a local upper bound on transit plus cache age, even across clock skew.
            reported["expired"] = age < 0 or age >= (expires - source_stamp).total_seconds()
            reported["expires_at_local_bound"] = (window_start + (expires - source_stamp)).isoformat()
        elif stamp is not None:
            reported["expired"] = expires is None or expires <= reference
        elif expires and source_stamp and expires <= source_stamp:
            # The recipient had already observed expiration on its own clock.
            reported["expired"] = True
        else:
            # Old caches and relay responses may have no local request time. Preserve
            # the reported declaration as history without treating it as current.
            result["last_declaration"] = result.pop("declaration")
    stale = age is None or not 0 <= age <= 60
    return {**result, "status": "observed" if has_row and refresh else "cached" if has_row else "unknown",
            "host_state": result["host_state"] if not stale and result.get("host_state") in {"idle", "busy"} else "unknown",
            "last_host_state": result.get("host_state", "unknown"), "host_observation_stale": stale,
            "observation_age_seconds": None if age is None else round(age, 1),
            "age_basis": "local_request_upper_bound" if window_start else "source_clock" if stamp else "unknown",
            "model_calls": 0}


def before_send(root, envelope, intent):
    """Return the original sender-clock lower bound, even on a retry before the first result was saved."""
    with closing(database(root)) as db, db:
        row = (envelope["id"], address_key(root, envelope.get("sender_endpoint")),
               address_key(root, envelope.get("recipient_identity")),
               transport.directory(root).identity_key(envelope["to"]), intent, now(), envelope.get("reply_to"))
        inserted = db.execute("""INSERT OR IGNORE INTO dispatches(id,author,recipient,peer,intent,issued,parent)
                                 VALUES(?,?,?,?,?,?,?)""", row).rowcount
        saved = db.execute("SELECT author,recipient,peer,intent,parent,issued FROM dispatches WHERE id=?", (row[0],)).fetchone()
        if tuple(saved[:5]) != (*row[1:5], row[6]):
            raise ValueError("The message ID already belongs to another exchange or intent.")
        # Keep the old nine-column dispatch format. A parent alone does not distinguish
        # an actual reply from a receipt. A retry cannot upgrade a legacy untyped row.
        is_reply = bool(row[6] and envelope.get("kind") == "reply"
                        and envelope.get("sender_endpoint") and envelope.get("recipient_identity"))
        if inserted:
            db.execute("DELETE FROM reply_dispatches WHERE id=?", (row[0],))
            if is_reply:
                db.execute("INSERT INTO reply_dispatches(id) VALUES(?)", (row[0],))
        elif not is_reply and db.execute("SELECT 1 FROM reply_dispatches WHERE id=?", (row[0],)).fetchone():
            raise ValueError("The message ID already belongs to a substantive reply.")
        # Legacy dispatch rows did not retain kind or the provenance of their author.
        # A later replay cannot supply that evidence for an earlier send.
        src = envelope.get("sender_identity_source")
        if (inserted and src in {"cli_host", "mcp_metadata", "explicit"}
                and envelope.get("kind", "message") in {"message", "reply"}
                and envelope.get("sender_endpoint") and envelope.get("recipient_identity")):
            if src == "explicit":
                db.execute("INSERT OR IGNORE INTO prior_explicit_letters(id) VALUES(?)", (row[0],))
            else:
                db.execute("INSERT OR IGNORE INTO prior_chat_letters(id) VALUES(?)", (row[0],))
        return saved["issued"]


def _local_mail_closed(db, root, identifier, actor, target):
    """Only address-matched original reads/withdrawals and substantive replies conclude a letter."""
    def matches(encoded, endpoint):
        value = json.loads(encoded or "null")
        return isinstance(value, dict) and messages.matches_participant(value, endpoint, exact=True, root=root)

    for letter, kind, parent, sender, recipient, read, reader, withdrawn in db.execute(
        """SELECT id,kind,reply_to,sender_endpoint,recipient_identity,read_at,read_by_endpoint,withdrawn_at
           FROM messages WHERE id=? OR (reply_to=? AND kind='reply')""", (identifier, identifier)
    ):
        if (letter == identifier and matches(sender, actor) and matches(recipient, target)
                and (withdrawn or (read and matches(reader, target)))):
            return True
        if (kind == "reply" and parent == identifier and not withdrawn
                and matches(sender, target) and matches(recipient, actor)):
            return True
    return False


def _submission_static_or_pending(sent):
    if sent.get("session_accepted") is True:
        return False
    scope = (sent.get("delivery_receipt") or {}).get("scope")
    if scope in {"current_turn", "next_turn", "original_session"}:
        return False
    from src.runtime import wake_recovery
    attempt = sent.get("native_attempt") or {}
    if wake_recovery.static_wake_reason(attempt) or wake_recovery.static_wake_reason(sent):
        return True
    wr = sent.get("wake_recovery") or {}
    if wr.get("scheduled") is True or wr.get("parked") is True or wr.get("static") is True:
        return True
    return False


def prior_contact_hint(root, actor, target, *, actor_source, exclude_id=None, persist_throttle=True):
    """A local, advisory check. No carrier calls, recipient probes or message bodies."""
    if actor_source not in {"cli_host", "mcp_metadata", "explicit"} or not actor or not target:
        return None
    directory = transport.directory(root)
    if not directory.same(actor["device"], directory.node):
        return None
    state = Path(root) / "state"
    ids = []
    intents = []
    any_top_warning_trigger = False
    any_static_or_i4 = False
    any_remote_unverified_evidence = False
    earliest_issued_ts = None
    deadline = time.monotonic() + 0.38
    now_utc = datetime.now(timezone.utc)
    with ExitStack() as stack:
        def open_readonly(name):
            path = state / name
            if not path.is_file():
                return None
            db = stack.enter_context(closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.08)))
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            return db

        db = open_readonly("mail-contact.sqlite3")
        if db is None:
            return None
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        wanted_tag = "explicit" if actor_source == "explicit" else "bound"
        table_name = "prior_explicit_letters" if wanted_tag == "explicit" else "prior_chat_letters"
        if table_name not in tables:
            return None

        key = (address_key(root, actor), address_key(root, target))
        candidates = db.execute(f"""SELECT d.id,d.intent,d.issued,d.submitted,e.received FROM dispatches d
            JOIN {table_name} p ON p.id=d.id
            LEFT JOIN letter_evidence e ON e.id=d.id AND e.author=d.author AND e.recipient=d.recipient
            WHERE d.author=? AND d.recipient=? AND d.id IS NOT ? AND d.submitted IS NOT NULL
              AND e.read_at IS NULL AND e.withdrawn IS NULL AND e.reply_json IS NULL
            ORDER BY d.issued DESC,d.id DESC LIMIT 64""", (*key, exclude_id))
        first = candidates.fetchmany(2)
        if not first:
            return None
        inbox = open_readonly("messages.sqlite3")
        required = {"sender_endpoint", "recipient_identity", "read_by_endpoint", "withdrawn_at", "read_at", "reply_to", "kind"}
        if inbox and not required <= {r[1] for r in inbox.execute("PRAGMA table_info(messages)")}:
            return None
        peer = directory.identity_key(target["device"])
        remote = not directory.same(peer, directory.node)
        control = open_readonly("mail-control.sqlite3") if remote else None
        reports = open_readonly("sent-mail.sqlite3") if remote else None
        if reports and not reports.execute("SELECT 1 FROM sqlite_master WHERE name='report_requests'").fetchone():
            reports = None
        closed = {r[0] for r in control.execute("""SELECT DISTINCT letter_id FROM requests WHERE peer=?
                AND json_extract(result,'$.ok')=1 AND json_extract(result,'$.scope')='recipient_mailbox'
                AND json_extract(result,'$.id')=letter_id
                AND (json_extract(result,'$.withdrawn_at') IS NOT NULL OR
                     (json_extract(result,'$.read_scope')='session' AND json_extract(result,'$.read_at') IS NOT NULL))
                """, (peer,))} if control else set()
        throttle_row = None
        scope_key = json.dumps([*key, wanted_tag], separators=(",", ":"))
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='prior_hint_throttle'").fetchone():
            throttle_row = db.execute("SELECT last_emitted_at FROM prior_hint_throttle WHERE scope_key=?",
                                      (scope_key,)).fetchone()
        for identifier, l_intent, l_issued, submission, received in chain(first, candidates):
            if time.monotonic() >= deadline:
                return None
            if identifier in closed:
                continue
            sent = json.loads(submission)
            if not isinstance(sent, dict):
                continue
            if not (received or sent.get("inbox_status") in {"received", "duplicate"} or sent.get("status") in
                    {"queue_acknowledged", "broker_acknowledged", "submission_unconfirmed", "inbox_unknown", "copy_unverified"}):
                continue
            if inbox and _local_mail_closed(inbox, root, identifier, actor, target):
                continue
            if reports:
                saved = reports.execute("SELECT author,report FROM report_requests WHERE id=? AND peer=?",
                                        (identifier, peer)).fetchone()
                if saved and saved[1] and outbox._can_view(root, actor, False, saved[0]):
                    report = json.loads(saved[1])
                    if isinstance(report, dict) and report.get("session_status") == "recalled":
                        continue
            ids.append(identifier)
            intents.append(l_intent)
            if remote and not received:
                any_remote_unverified_evidence = True
            issued_ts = _timestamp(l_issued)
            if issued_ts and (earliest_issued_ts is None or issued_ts < earliest_issued_ts):
                earliest_issued_ts = issued_ts
            from src.runtime import wake_recovery
            attempt = sent.get("native_attempt") or {}
            if wake_recovery.static_wake_reason(attempt) or wake_recovery.static_wake_reason(sent):
                any_static_or_i4 = True
            if l_intent not in {"inform", "invite"} or _submission_static_or_pending(sent):
                any_top_warning_trigger = True

    if not ids:
        return None
    stale_extra = {"evidence_stale": True} if (remote and any_remote_unverified_evidence) else {}
    pure_one_way = all(i in {"inform", "invite"} for i in intents)

    # Step 1: Unexpired maintenance / quota_limited / busy declaration suppresses pure inform/invite backlogs.
    decl = declaration(root, actor, target)
    if decl and decl.get("expired") is False and decl.get("state") in {"maintenance", "quota_limited", "busy"} and pure_one_way:
        return None

    # Step 2: Pure inform/invite backlog (without static/I4 failure) produces only low-noise inform_backlog at most once per 24h.
    if pure_one_way and not any_static_or_i4:
        last_ts = _timestamp(throttle_row[0]) if (throttle_row and throttle_row[0]) else None
        if last_ts and (now_utc - last_ts).total_seconds() < 86400:
            return None
        if persist_throttle:
            try:
                with closing(database(root)) as wdb, wdb:
                    wdb.execute("INSERT OR REPLACE INTO prior_hint_throttle VALUES(?,?)", (scope_key, now()))
            except sqlite3.Error:
                pass
        return {"status": "inform_backlog_recorded", "inform_backlog": {"count": len(ids)}, **stale_extra}

    # Step 3: Top-level warning fires only when an open request_* / unclosed letter or static/I4/pending wake exists.
    if not any_top_warning_trigger:
        return None

    # Step 4: 120-second grace period anchored to the earliest unclosed prior dispatches.issued timestamp (RR7-F10).
    if earliest_issued_ts and (now_utc - earliest_issued_ts).total_seconds() < PRIOR_GRACE_SECONDS:
        return None

    # Step 5: Emit hint (count-only without sample_ids for explicit or profile-bearing callers; evidence_stale for remote).
    if actor_source == "explicit":
        return {
            "status": "prior_read_or_reply_unconfirmed",
            "unread_count": len(ids),
            "minimum_count": len(ids),
            "hint_zh": "先用 msg status 核对原信状态。若原信尚未被收件会话读取或已过时，可用 msg recall 撤回或用 msg replace 替换。",
            **stale_extra,
        }
    hint = {
        "status": "prior_read_or_reply_unconfirmed",
        "minimum_count": len(ids),
        "next": "Check the original IDs with msg status. Consider msg recall or msg replace if the earlier letters are obsolete.",
        "hint_zh": "先用 msg status 核对原号。若原信已过时，可考虑用 msg recall 撤回或用 msg replace 替换。",
        **stale_extra,
    }
    if not (actor.get("codex_home") or actor.get("claude_home")):
        hint["sample_ids"] = ids[:2]
    return hint


def _code(value, *, upper=False):
    pattern = r"[A-Z][A-Z0-9_]{0,63}" if upper else r"[a-z][a-z0-9_]{0,63}"
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def native_recipe_signal(native, client=None):
    public = recipe_guidance.signal(native.get("recipe_feedback"))
    if public:
        return public
    public = recipe_guidance.native_check(client or native.get("client"), native)
    if public:
        return public
    if native.get("status") in ("unknown", "binding_unverified") and any(
            native.get(field) is True for field in ("send_attempted", "submitted", "native_write_confirmed")):
        return {"reason": "unclassified_receiver", "can_retry_after_check": False}
    return None


def _channel_event_id(value):
    """Only the digest is public. Never store the private channel event."""
    return value if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) else None


def native_attempt(result, observed_at=None, *, started_at=None):
    """Body-free record of one send's native attempt: route, stable codes, proven outcome and times.

    Built from session_notification, which still holds the adapter's full return. Only defined
    codes are copied; messages, next steps and local paths stay in that per-channel record.
    started_at is captured before publication on the sender. observed_at is a return
    time, never a substitute for the start. Channel event clocks belong to the receiver.
    """
    native = result.get("session_notification")
    if not isinstance(native, dict) or native.get("status") == "not_attempted":
        return None
    from src.runtime import wake_recovery
    scope = (result.get("delivery_receipt") or {}).get("scope", "unknown")
    raw_rejected = wake_recovery._rejected(native, result.get("requested_delivery_mode"), scope)
    admission = wake_recovery.native_admission_state(native, result.get("requested_delivery_mode"), scope)
    client = result.get("client")
    received = ((result.get("inbox_delivery") or {}).get("message") or {}).get("received_at")
    outcome_label = "accepted" if admission == "accepted" else ("refused_before_write" if raw_rejected else "unconfirmed")
    record = {"transport": _code(result.get("transport")),
              "client": client if isinstance(client, str) and 0 < len(client) <= 64 else None,
              "delivery_mode": _code(result.get("delivery_mode")),
              "inbox_received_at": received if _timestamp(received) else None,
              "status": _code(native.get("status")) or "unknown",
              "error_code": _code(native.get("error_code"), upper=True),
              "diagnostic_code": _code(native.get("diagnostic_code")),
              "outcome": outcome_label,
              # A native attempt follows a confirmed inbox copy; host placement is proven only on acceptance.
              "stage": scope if admission == "accepted" else "mailbox",
              "observed_at": observed_at or now()}
    if _timestamp(started_at):
        record["started_at"] = started_at
    channel_receipt = (native.get("read_status") == "explicit_native_tool_receipt"
                       and native.get("admission_evidence") == "official_channel_receipt_tool")
    channel_fields = ("channel_received_at", "channel_dispatched_at", "channel_receipt_at")
    channel_times = {field: native[field] for field in channel_fields
                     if isinstance(native.get(field), str) and len(native[field]) <= 64 and _timestamp(native[field])}
    fresh_channel = (channel_receipt and native.get("status") == "already_admitted"
                     and len(channel_times) == len(channel_fields))
    event_id = _channel_event_id(native.get("channel_event_id"))
    first_request = (event_id and result.get("inbox_status") == "received"
                     and native.get("message_id", result.get("id")) == result.get("id"))
    generic = (first_request and native.get("status") == "already_admitted"
               and native.get("admission_evidence") == "official_channel_receipt_tool"
               and native.get("read_status") == "unverified")
    if (result.get("route_reused") or result.get("replayed") or result.get("repeat_suppressed")
            or result.get("inbox_status") == "duplicate"
            or (result.get("inbox_delivery") or {}).get("status") == "duplicate"
            or native.get("repeat_suppressed") or native.get("replayed") or native.get("promotion")
            or (isinstance(native.get("admission"), dict) and native["admission"].get("replayed"))
            or native.get("admission_evidence") == "original_letter_ledger"
            or (str(native.get("status", "")).startswith("already_") and not (fresh_channel or generic))):
        record["replayed"] = True
    # A lookup may later recover the first request's receipt. Retain only its
    # original digest, never one belonging to a retry or to a different letter.
    pending = native.get("status") == "unknown" and native.get("error_code") in (
        "OFFICIAL_CHANNEL_NO_NATIVE_ACK", "OFFICIAL_CHANNEL_TRANSPORT_UNVERIFIED")
    if first_request and (pending or fresh_channel or generic) and not record.get("replayed"):
        record["channel_event_id"] = event_id
    from src.adapters import claude_hook_state, recipe_guidance
    if native.get("listener_state") in claude_hook_state.LISTENER_STATES:
        record["listener_state"] = native["listener_state"]
    if native.get("wait_hook") in claude_hook_state.WAIT_HOOK_STATES:
        record["wait_hook"] = native["wait_hook"]
    if recipe_guidance.numeric_version(native.get("host_version")):
        record["host_version"] = native["host_version"]
    if native.get("placement") in ("unverified", "current_turn", "next_turn", "original_session"):
        # R06: an admission whose busy/queue placement the adapter could not verify (Antigravity) is not a wake.
        record["placement"] = native["placement"]
    elif admission == "accepted" and isinstance(client, str):
        from src.adapters import sessions
        try:
            if sessions.descriptor(client).get("busy_placement") == "unverified":
                record["placement"] = "unverified"  # the client's contract says placement is never verified
        except (KeyError, ValueError):
            pass
    if (admission == "accepted" and scope == "original_session" and "placement" not in record
            and not channel_receipt):
        # R06 (refute2 N1, I1): an admission into the original session (xdev's own accepted_placement_unknown: a
        # Claude pipe note's marker in the transcript, a portable host's original_session ack, a host ledger's
        # earlier acceptance) does not show the note was taken up as a turn. Only the chat's own receipt tool does.
        record["placement"] = "unverified"
    if admission == "accepted" and channel_receipt:
        # R06 (refute3 O5): mark the chat's own receipt-tool admission, so a record without it and without a placement
        # (written before this repair) is judged unverified.
        record["read_status"] = "explicit_native_tool_receipt"
        record.update(channel_times)
    from src.adapters import claude_pipe_route
    pipe = claude_pipe_route.public_summary(native.get("native_pipe"))  # P2: codes only, never text
    if pipe:
        record["native_pipe"] = pipe
    from src.runtime import reception_consent  # P3: reception set up by this send under the install consent
    setup = reception_consent.public_summary(native.get("reception_setup"))
    if setup:
        record["reception_setup"] = setup
    outcome = native.get("outcome")
    conflicting_success = outcome == "not_submitted" and native.get("ok") is True
    if (scope == "unknown" and not raw_rejected and outcome != "unknown" and not conflicting_success
            and not any(native.get(key) is True for key in wake_recovery.WRITE_EVIDENCE)
            and (outcome == "not_submitted" or native.get("status") in
                 ("target_mismatch", "address_mismatch", "recalled", "archived", "receipt_suppressed")
                 or (native.get("status") == "unsupported" and native.get("submitted") is False))):
        record["outcome"] = "stopped_before_write"
    if scope == "unknown":
        record["recipe_signal"] = native_recipe_signal(native, client)
        static_reason = wake_recovery.static_wake_reason(native)
        if static_reason:
            record["static_reason"] = static_reason
    return {key: value for key, value in record.items() if value is not None}


def declaration(root, actor, target):
    """The addressed chat's latest availability declaration known on this device, or None."""
    if not target:
        return None
    if transport.directory(root).same(target.get("device"), transport.node(root)):
        ro_db = _ro_database(root)
        row = None
        if ro_db is not None:
            try:
                with closing(ro_db):
                    if ro_db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='presence'").fetchone():
                        row = ro_db.execute("SELECT * FROM presence WHERE address=?", (address_key(root, target),)).fetchone()
            except sqlite3.Error:
                row = None
        if not row:
            return None
        expires = _timestamp(row["expires"])
        return {"state": row["state"], "source": "recipient_declaration", "reason": row["note"],
                "observed_at": row["observed"], "expires_at": row["expires"],
                "expired": expires is None or expires <= datetime.now(timezone.utc)}
    return cached(root, target, actor=actor).get("declaration")


def after_send(root, identifier, result):
    """Persist one sender view. A repeated ACK cannot re-date the original admission.

    The send caller also consumes this exact attempt before rendering its immediate
    response. The current operation's status and its transport diagnostics stay intact.
    """
    fields = ("transport", "status", "inbox_status", "session_status", "session_accepted",
              "current_turn_accepted", "return_channel", "error_code", "requested_delivery_mode", "client",
              "native_attempt")
    evidence = {k: result[k] for k in fields if k in result}
    if result.get("wake_recovery"):
        evidence["wake_recovery"] = result["wake_recovery"]
    if result.get("delivery_receipt", {}).get("scope"):
        evidence["delivery_receipt"] = {"scope": result["delivery_receipt"]["scope"]}
    with closing(database(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT issued,submitted,parent FROM dispatches WHERE id=?", (identifier,)).fetchone()
        if previous is None:
            return {}
        saved = json.loads(previous["submitted"] or "{}")
        prior = saved.get("native_attempt") if isinstance(saved.get("native_attempt"), dict) else {}
        current = evidence.get("native_attempt") or {}
        stamped = now()
        if previous["parent"] and evidence.get("inbox_status") in ("received", "duplicate"):
            # A receipt, a failed call, and an unsubmitted draft have no such row or
            # no confirmed_at. Do not backdate a successful retry to the failed call.
            db.execute("UPDATE reply_dispatches SET confirmed_at=? WHERE id=? AND confirmed_at IS NULL",
                       (stamped, identifier))
        if current:
            current = dict(current)
            # A caller can race the initial send or omit the optional start. The
            # persisted first issue is the only safe sender-side start for this ID.
            if (_timestamp(previous["issued"]) and
                    ("started_at" in current or current.get("outcome") == "accepted")):
                current["started_at"] = previous["issued"]
            else:
                current.pop("started_at", None)
            if (result.get("route_reused") or result.get("replayed") or result.get("repeat_suppressed")
                    or evidence.get("inbox_status") == "duplicate"):
                current["replayed"] = True
            if (saved or current.get("replayed") or evidence.get("inbox_status") != "received"
                    or not _channel_event_id(current.get("channel_event_id"))):
                current.pop("channel_event_id", None)
            evidence["native_attempt"] = current
        # A duplicate can finish before the initial call. Only a fresh, non-duplicate
        # admission may replace a replay-only observation in that case.
        original = (current.get("outcome") == "accepted" and evidence.get("inbox_status") == "received"
                    and not current.get("replayed") and prior.get("replayed") is True
                    and current.get("read_status") != "explicit_native_tool_receipt")
        retained = (prior.get("outcome") == "accepted" or saved.get("session_accepted") is True) and not original
        prior_event = _channel_event_id(prior.get("channel_event_id")) and not prior.get("replayed")
        if prior and (retained or prior_event):
            evidence["native_attempt"] = prior
        elif saved and current and not original:
            current["replayed"] = True
            if prior.get("inbox_received_at"):
                current["inbox_received_at"] = prior["inbox_received_at"]
            if (current.get("error_code") == prior.get("error_code") == "CLAUDE_HOOK_SIGNAL_WRITTEN"
                    and prior.get("observed_at")):
                current["observed_at"] = prior["observed_at"]
        # A successful lookup of a previously uncertain GitHub upload upgrades
        # the carrier status, but is not another attempt to wake the recipient.
        reconciled = (saved.get("status") == "submission_unconfirmed" and result.get("lookup_status") == "confirmed"
                      and evidence.get("status") == "queue_acknowledged" and result.get("ok") is True)
        if reconciled:
            evidence = {**saved, **evidence}
        if saved and (prior_event or (result.get("route_reused") and not reconciled)
                      or (retained and saved.get("delivery_receipt") == evidence.get("delivery_receipt"))
                      or (retained and evidence.get("session_accepted") is not True)
                      or (saved.get("inbox_status") in ("received", "duplicate")
                          and evidence.get("inbox_status") not in ("received", "duplicate"))
                      or (saved.get("status") in ("broker_acknowledged", "queue_acknowledged")
                          and not result.get("ok"))):
            evidence = saved
        if evidence != saved:
            db.execute("UPDATE dispatches SET submitted=?,recorded=? WHERE id=?", (json.dumps(evidence), stamped, identifier))
    if "native_attempt" in evidence:
        result["native_attempt"] = evidence["native_attempt"]
    else:
        result.pop("native_attempt", None)
    return evidence


def first_reply_at(root, identifier, receiver):
    """Earliest confirmed substantive reply from this exact chat to the original author.

    Use only this device's clock. Never infer the kind or success of an older
    dispatch from its parent, a bare issue time, or another letter's acknowledgement.
    """
    inbox = root / "state" / "messages.sqlite3"
    if not identifier or not receiver or not inbox.is_file():
        return None
    try:
        with closing(sqlite3.connect(inbox.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            parent = db.execute("SELECT sender_endpoint,recipient_identity FROM messages WHERE id=? "
                                "AND withdrawn_at IS NULL AND kind IN ('message','reply') AND envelope_version>=2",
                                (identifier,)).fetchone()
            withdrawn = {row[0] for row in db.execute("SELECT id FROM messages WHERE reply_to=? "
                         "AND kind='reply' AND withdrawn_at IS NOT NULL", (identifier,))}
        if not parent:
            return None
        author, target = (json.loads(value or "null") for value in parent)
        if not author or not messages.matches_participant(target, receiver, root=root, exact=True):
            return None
        pair = (identifier, address_key(root, receiver), address_key(root, author))
        db = _ro_database(root)
        if db is None:
            return None
        with closing(db):
            rows = db.execute("""SELECT d.id,d.issued,r.confirmed_at FROM dispatches d
                JOIN reply_dispatches r ON r.id=d.id
                LEFT JOIN letter_evidence e ON e.id=d.id AND e.author=d.author AND e.recipient=d.recipient
                WHERE d.parent=? AND d.author=? AND d.recipient=? AND e.withdrawn IS NULL
                  AND r.confirmed_at IS NOT NULL""", pair)
            found = []
            for mid, issued, confirmed in rows:
                start, end = _timestamp(issued), _timestamp(confirmed)
                if mid not in withdrawn and start and end and start <= end:
                    found.append((end, confirmed))
        return min(found)[1] if found else None
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None


def dispatch(root, identifier, actor, *, as_device=False):
    ro_db = _ro_database(root)
    row = None
    if ro_db is not None:
        try:
            with closing(ro_db):
                if ro_db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatches'").fetchone():
                    row = ro_db.execute("SELECT * FROM dispatches WHERE id=?", (identifier,)).fetchone()
        except sqlite3.Error:
            row = None
    if row and outbox._can_view(root, actor, as_device, row["author"]):
        from src.runtime import wake_source
        target = json.loads(row["recipient"])
        submitted = wake_source.with_channel_proof(root, identifier, target, json.loads(row["submitted"] or "{}"))
        return {"recipient": target, "peer": row["peer"], "intent": row["intent"],
                "issued_at": row["issued"], "submission": submitted,
                "submission_observed_at": row["recorded"], "parent": row["parent"]}
    # Older sends recorded exact actors and targets but not their local times or intent.
    path = root / "state" / "sent-mail.sqlite3"
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if {"sent_authors", "sent"} <= tables:
                row = db.execute("SELECT a.author,s.recipient FROM sent_authors a JOIN sent s ON a.id=s.id "
                                 "WHERE a.id=?", (identifier,)).fetchone()
                if row and outbox._can_view(root, actor, as_device, row[0]):
                    target = json.loads(row[1])
                    return {"recipient": target, "peer": target.get("device") if target else None,
                            "intent": None, "issued_at": None, "submission": {}, "submission_observed_at": None}
    return None


def related_reply(root, identifier, actor, target):
    """Show the latest exact reply, retaining the first live reply's clock for take-up."""
    path = root / "state" / "messages.sqlite3"
    if not path.is_file() or not all((actor, target)):
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        cols = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
        if not {"sender_endpoint", "recipient_identity", "received_at"} <= cols:
            return None
        present = " AND withdrawn_at IS NULL" if "withdrawn_at" in cols else ""
        latest = None
        for mid, recv, sender, destination in db.execute(
            "SELECT id,received_at,sender_endpoint,recipient_identity FROM messages WHERE reply_to=? AND kind='reply'"
            + present + " ORDER BY seq DESC", (identifier,)
        ):
            if (messages.matches_participant(json.loads(sender or "null"), target, root=root, exact=True)
                    and messages.matches_participant(json.loads(destination or "null"), actor, root=root, exact=True)):
                if latest is None:
                    latest = {"id": mid, "reply_to": identifier, "received_at": recv, "source": "local_addressed_inbox"}
                latest.update(first_id=mid, first_received_at=recv)
    return latest


def _known_reply(root, identifier, previous, linked):
    """A cached first reply survives a failed lookup, but not an explicit withdrawal."""
    if linked and linked.get("reply_to") != identifier:
        linked = None
    if not previous or previous.get("reply_to") != identifier:
        return linked
    first_id = previous.get("first_id") or previous.get("id")
    first_at = previous.get("first_received_at") or previous.get("received_at")
    if linked and first_id == linked.get("first_id"):
        return linked
    inbox = root / "state" / "messages.sqlite3"
    if inbox.is_file():
        try:
            with closing(sqlite3.connect(inbox.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                withdrawn = db.execute("SELECT 1 FROM messages WHERE id IN (?,?) AND reply_to=? "
                                       "AND withdrawn_at IS NOT NULL LIMIT 1",
                                       (first_id, previous.get("id") if not linked else first_id, identifier)).fetchone()
            if withdrawn:
                return linked
        except sqlite3.Error:
            return linked
    if not linked:
        return previous
    first = _timestamp(first_at)
    current = _timestamp(linked.get("first_received_at") or linked.get("received_at"))
    if first and current and first < current:
        return {**linked, "first_id": first_id, "first_received_at": first_at}
    return linked


def confirmed_delivery(root, identifier, actor, target, observation, linked):
    """Retain immutable, body-free facts about this exact exchange across failed status probes."""
    if not actor or not target:
        return observation, linked
    key = (identifier, address_key(root, actor), address_key(root, target))
    observed = observation or {}
    verified = (observed.get("ok") is True and observed.get("id") == identifier
                and observed.get("scope") == "recipient_mailbox")
    received = observed.get("received_at") if verified else None
    read = observed.get("read_at") if verified and observed.get("read_scope") == "session" else None
    withdrawn = observed.get("withdrawn_at") if verified else None
    placement = observed.get("host_placement") if received else None
    admission = None
    row = None
    ro_db = _ro_database(root)
    if ro_db is not None:
        try:
            with closing(ro_db):
                tables = {r[0] for r in ro_db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "letter_admissions" in tables:
                    admission = ro_db.execute("SELECT placement FROM letter_admissions WHERE id=? AND author=? AND recipient=?", key).fetchone()
                if "letter_evidence" in tables:
                    row = ro_db.execute("SELECT * FROM letter_evidence WHERE id=? AND author=? AND recipient=?", key).fetchone()
        except sqlite3.Error:
            admission, row = None, None
    cached_reply = row["reply_json"] if row else None
    linked = _known_reply(root, identifier, json.loads(cached_reply or "null"), linked)
    reply = json.dumps(linked) if linked else None
    needs_evidence_write = bool(
        (received and not (row and row["received"]))
        or (read and not (row and row["read_at"]))
        or (withdrawn and not (row and row["withdrawn"]))
        or (reply and reply != cached_reply)
    )
    cur_pl = admission[0] if admission else None
    needs_admission_write = bool(
        placement in {"original_session", "current_turn", "next_turn"}
        and (cur_pl is None or (cur_pl == "next_turn" and placement in {"original_session", "current_turn"})
             or (cur_pl != "current_turn" and placement == "current_turn"))
    )
    if needs_evidence_write or needs_admission_write:
        with closing(database(root)) as db, db:
            if needs_evidence_write:
                db.execute("""INSERT INTO letter_evidence VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(id,author,recipient) DO UPDATE SET
                    received=coalesce(received,excluded.received),read_at=coalesce(read_at,excluded.read_at),
                    withdrawn=coalesce(withdrawn,excluded.withdrawn),reply_json=coalesce(excluded.reply_json,reply_json)""",
                           (*key, received, read, withdrawn, reply))
            if needs_admission_write:
                db.execute("""INSERT INTO letter_admissions VALUES(?,?,?,?) ON CONFLICT(id,author,recipient)
                    DO UPDATE SET placement=excluded.placement WHERE placement='next_turn' OR excluded.placement='current_turn'""",
                           (*key, placement))
            admission = db.execute("SELECT placement FROM letter_admissions WHERE id=? AND author=? AND recipient=?", key).fetchone()
            row = db.execute("SELECT * FROM letter_evidence WHERE id=? AND author=? AND recipient=?", key).fetchone()
    if not row:
        return observation, linked
    evidence = dict(observed) if verified else {}
    evidence.update(id=identifier, ok=True, scope="recipient_mailbox", received_at=row["received"],
                    withdrawn_at=row["withdrawn"])
    if row["read_at"]:
        evidence.update(read_at=row["read_at"], read_scope="session")
    if admission:
        evidence["host_placement"] = admission[0]
    return evidence, linked
