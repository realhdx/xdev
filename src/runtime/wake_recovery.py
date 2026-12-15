"""Recover a definitely missed native wake on the receiving device, using the original letter."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

from src.adapters import delivery_contract, sessions
from src.runtime import messages, outbox, session_relay, transport


WINDOW = 24 * 60 * 60
CLAIM_LEASE_SECONDS = 180
ROUTES = {"local", "ssh-mail", "github", "relay", "sqs"}
REJECTIONS = {"requires_activation", "requires_receiver_binding", "deferred_in_inbox"}
# Authoritative static (non-self-healing) diagnostics: never polled on a 5s-300s loop;
# parked as state='parked_static' and re-armed only when local receiver state changes.
STATIC_DIAGNOSTIC_MAP = {
    "live_registration_unverified_version": "host_contract_changed",
    "file_hook_profile_disabled": "file_hook_profile_disabled",
    "file_hook_profile_not_enrolled": "file_hook_profile_not_enrolled",
    "file_hook_recipe_retired": "file_hook_recipe_retired",
    "profile_channel_retired": "profile_channel_retired",
    "legacy_recipe_retired": "legacy_recipe_retired",
    "pinned_profile_missing": "pinned_profile_missing",
    "ambiguous_file_hook_profile": "ambiguous_file_hook_profile",
}
STATIC_ERROR_MAP = {
    "CLAUDE_FILE_HOOK_DISABLED": "file_hook_profile_disabled",
    "CLAUDE_FILE_HOOK_NOT_ENROLLED": "file_hook_profile_not_enrolled",
    "CLAUDE_FILE_HOOK_RETIRED": "file_hook_recipe_retired",
    "CLAUDE_PROFILE_CHANNEL_RETIRED": "profile_channel_retired",
    "CLAUDE_RECIPE_RETIRED": "legacy_recipe_retired",
    "CLAUDE_PINNED_PROFILE_MISSING": "pinned_profile_missing",
    "CLAUDE_AMBIGUOUS_PROFILE_HOOK": "ambiguous_file_hook_profile",
}
FILE_HOOK_STATIC_REASONS = frozenset({
    "ambiguous_file_hook_profile",
    "file_hook_profile_disabled",
    "file_hook_profile_not_enrolled",
    "file_hook_recipe_retired",
    "pinned_profile_missing",
})
STATIC_REASONS = frozenset(STATIC_DIAGNOSTIC_MAP.values()) | frozenset(STATIC_DIAGNOSTIC_MAP.keys())
_REARM_POLL_AT = {}
# A refusal to promote an existing item can arrive after its first host write.
# Preserve these facts when a relay records or replays the native response.
WRITE_EVIDENCE = ("session_accepted", "original_accepted", "original_admitted", "current_turn_accepted",
                  "submitted", "send_attempted", "native_write_attempted", "native_write_confirmed",
                  "native_submission_returned")
ENVELOPE = ("id", "from", "to", "text", "subject", "kind", "reply_to", "envelope_version",
            "sender_endpoint", "sender_identity_source", "recipient_identity", "recipient_endpoint",
            "reply_endpoint", "letter_attachment", "group", "communication_intent")


def static_wake_reason(record):
    """Classify a native/attempt record as static (non-polling) strictly from diagnostic/error codes."""
    if not isinstance(record, dict):
        return None
    diag = record.get("diagnostic_code")
    if isinstance(diag, str) and diag in STATIC_DIAGNOSTIC_MAP:
        return STATIC_DIAGNOSTIC_MAP[diag]
    err = record.get("error_code")
    if isinstance(err, str) and err in STATIC_ERROR_MAP:
        return STATIC_ERROR_MAP[err]
    for field in ("recipe_signal", "recipe_feedback"):
        sig = record.get(field)
        if isinstance(sig, dict) and sig.get("reason") == "host_contract_changed":
            return "host_contract_changed"
    return None


def classify_readiness_probe(root, client, session, profile, probe, *, allow_queue=True):
    """Shared (state, status, reason) -> static code classifier for readiness probes (Decision 1.1 / N2 & v1.3 §4.3.7)."""
    if not isinstance(probe, dict) or probe.get("state") == "ready":
        return None
    p_state = probe.get("state")
    if p_state == "ambiguous":
        if client == "claude":
            if not allow_queue:
                return None
            if probe.get("reason") == "ambiguous_file_hook_profile":
                return "ambiguous_file_hook_profile"
            from src.adapters import claude_file_hook
            slot = claude_file_hook.lookup_slot(root, session, profile)
            if slot.get("state") == "ambiguous":
                return "ambiguous_file_hook_profile"
            return None
        return static_wake_reason({"diagnostic_code": probe.get("reason"), "error_code": probe.get("error_code")})
    if (allow_queue and p_state == "not_ready"
            and probe.get("status") == "binding_unverified" and probe.get("reason") == "no_host_receiver"):
        return "file_hook_recipe_retired"
    return static_wake_reason({"diagnostic_code": probe.get("reason"), "error_code": probe.get("error_code")})


def _current_xdev_version():
    try:
        return json.loads((Path(__file__).resolve().parents[1] / "product.json").read_text(encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError):
        return ""


def _path(root):
    return Path(root) / "state" / "wake-recovery.sqlite3"


def _check_companions(root):
    from src.runtime.wake_worker import _check_wake_companions
    return _check_wake_companions(root)


def _ro_open(root, *, timeout=0.03, ignore_recent_busy=False):
    from src.runtime.wake_worker import _RECENT_LEDGER_BUSY
    path = _check_companions(root)
    busy_at = None if ignore_recent_busy else _RECENT_LEDGER_BUSY.get(os.path.normcase(str(path.resolve())))
    eff_timeout = 0.0 if (busy_at is not None and (time.monotonic() - busy_at) < 2.0) else timeout
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=eff_timeout)
    db.row_factory = sqlite3.Row
    return db


def _ensure_wakes_schema(db):
    from src.runtime.wake_worker import _meta_table
    db.execute("""CREATE TABLE IF NOT EXISTS wakes(
        id TEXT PRIMARY KEY, route TEXT NOT NULL, peer TEXT NOT NULL, notice TEXT NOT NULL,
        state TEXT NOT NULL, due REAL NOT NULL, expires REAL NOT NULL, probes INTEGER NOT NULL DEFAULT 0,
        result TEXT, unwritten_token TEXT, reason TEXT, notice_only INTEGER NOT NULL DEFAULT 0)""")
    cols = {c[1] for c in db.execute("PRAGMA table_info(wakes)")}
    if "reason" not in cols:
        db.execute("ALTER TABLE wakes ADD COLUMN reason TEXT")
    if "notice_only" not in cols:
        db.execute("ALTER TABLE wakes ADD COLUMN notice_only INTEGER NOT NULL DEFAULT 0")
    db.execute("CREATE INDEX IF NOT EXISTS due_wakes ON wakes(route, state, due)")
    _meta_table(db)


def _begin_immediate_with_deadline(db, deadline):
    """Acquire BEGIN IMMEDIATE using <=150ms PRAGMA busy_timeout slices without set_progress_handler."""
    while True:
        rem = deadline - time.monotonic()
        ms = 0 if rem <= 0 else max(1, min(150, int(rem * 1000)))
        db.execute(f"PRAGMA busy_timeout = {ms}")
        t0 = time.monotonic()
        try:
            db.execute("BEGIN IMMEDIATE")
            post_ms = max(50, min(500, int(max(0.05, deadline - time.monotonic()) * 1000)))
            db.execute(f"PRAGMA busy_timeout = {post_ms}")
            return
        except sqlite3.OperationalError as err:
            if not _busy(err):
                raise
            rem2 = deadline - time.monotonic()
            if rem2 <= 0:
                raise
            if (time.monotonic() - t0) < 0.005:
                time.sleep(min(0.01, rem2))


def _begin_immediate_and_schema(db, deadline):
    _begin_immediate_with_deadline(db, deadline)
    _ensure_wakes_schema(db)


def _open(root, *, timeout=10, deadline=None):
    from src.runtime.wake_worker import _enable_wal
    path = _check_companions(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    if deadline is not None:
        db = sqlite3.connect(path, timeout=0.0)
        try:
            db.row_factory = sqlite3.Row
            if (deadline - time.monotonic()) >= 0.5:
                _enable_wal(db, restore_timeout_ms=150)
            return db
        except BaseException:
            db.close()
            raise
    db = sqlite3.connect(path, timeout=timeout)
    try:
        db.row_factory = sqlite3.Row
        _enable_wal(db, restore_timeout_ms=int(timeout * 1000))
        _ensure_wakes_schema(db)
        return db
    except BaseException:
        db.close()
        raise


def _sync_version_rearm(db, now):
    cur_ver = _current_xdev_version()
    if not cur_ver:
        return 0
    prev = db.execute("SELECT value FROM worker_meta WHERE key='last_xdev_version'").fetchone()
    rearmed = 0
    if prev and prev[0] and prev[0] != cur_ver:
        rearmed += db.execute(
            "UPDATE wakes SET state=CASE WHEN COALESCE(notice_only,0)=1 THEN 'notice_due' ELSE 'pending' END, "
            "due=?, result=NULL "
            "WHERE state='parked_static' AND expires>? AND "
            "(reason IN ('host_contract_changed','live_registration_unverified_version') "
            "OR json_extract(CASE WHEN json_valid(result) THEN result END, '$.static_reason')='host_contract_changed')",
            (now, now),
        ).rowcount
    elif not prev:
        rearmed += db.execute(
            "UPDATE wakes SET state=CASE WHEN COALESCE(notice_only,0)=1 THEN 'notice_due' ELSE 'pending' END, "
            "due=?, result=NULL "
            "WHERE state='parked_static' AND expires>? AND json_valid(result) "
            "AND json_extract(result, '$.xdev_version') IS NOT NULL AND json_extract(result, '$.xdev_version') <> ? "
            "AND (reason IN ('host_contract_changed','live_registration_unverified_version') "
            "OR json_extract(result, '$.static_reason')='host_contract_changed')",
            (now, now, cur_ver),
        ).rowcount
    if not prev or prev[0] != cur_ver:
        db.execute("INSERT OR REPLACE INTO worker_meta VALUES ('last_xdev_version',?,?)", (cur_ver, now))
    return rearmed


AD7_WAKE_NOTICE_SCHEMA = "xdev.wake-notice.v1"


def wake_notice_id(orig_id, event):
    raw_key = json.dumps([AD7_WAKE_NOTICE_SCHEMA, orig_id, event], separators=(",", ":"), ensure_ascii=False)
    return "xdev-wake-notice-" + hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


_WAKE_NOTICE_ID_RE = re.compile(r"xdev-wake-notice-[0-9a-f]{64}")


def wake_notice_body(text, original_id=None):
    """Parsed AD7 body, or None. Bodies written before B have no origin and count as 'send' (never wake)."""
    try:
        body = json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return None
    if (not isinstance(body, dict) or body.get("schema") != AD7_WAKE_NOTICE_SCHEMA
            or body.get("event") not in ("parked", "expired") or not isinstance(body.get("message_id"), str)
            or (original_id is not None and body["message_id"] != original_id)):
        return None
    return {**body, "origin": "recovery" if body.get("origin") == "recovery" else "send"}


def is_wake_notice(item, root):
    """B (D89): True only for an AD7 receipt as _emit_local_wake_receipt writes it for a local request_* letter."""
    if not isinstance(item, dict) or item.get("kind") != "receipt":
        return False
    notice_id = item.get("id")
    if (not isinstance(notice_id, str) or not _WAKE_NOTICE_ID_RE.fullmatch(notice_id)
            or not isinstance(item.get("reply_to"), str)):
        return False
    body = wake_notice_body(item.get("text"), item["reply_to"])
    if body is None or notice_id != wake_notice_id(body["message_id"], body["event"]):
        return False
    if (item.get("sender_endpoint") is not None or item.get("sender_endpoint_error")
            or item.get("communication_intent") is not None):
        return False
    devices = transport.directory(root)
    recipient = item.get("recipient_identity")
    if (not devices.same(item.get("from"), devices.node) or not devices.same(item.get("to"), devices.node)
            or not isinstance(recipient, dict) or not recipient.get("client") or not recipient.get("session")
            or not devices.same(recipient.get("device"), devices.node)):
        return False
    original = messages.handle(root, "wait", {"id": body["message_id"], "timeout": 0}).get("message")
    if (not isinstance(original, dict) or original.get("kind") not in ("message", "reply")
            or original.get("communication_intent") not in ("request_reply", "request_action")):
        return False
    return messages.matches_participant(original.get("sender_endpoint"), recipient, exact=True, root=root)


def _wake_local_sender(root, notice_id, sender_chat, *, write_timeout=None):
    """B (D89): hook notice row plus .pulse for a local Claude sender. No sessions.notify, admission or remember."""
    if sender_chat.get("client") != "claude":
        return {"ok": False, "status": "client_not_supported"}
    from src.adapters import claude_file_hook
    return claude_file_hook.deliver_wake_notice(
        root, notice_id, sender_chat["session"], claude_home=sender_chat.get("claude_home"),
        timeout=write_timeout if write_timeout is not None else 2.0,
    )


def _wake_after_emit(root, notice_id, sender_chat, origin, write_timeout):
    """A failed wake leaves the receipt in the inbox and never changes what _emit returns."""
    if origin != "recovery":
        return None
    try:
        return _wake_local_sender(root, notice_id, sender_chat, write_timeout=write_timeout)
    except Exception:
        return None


def _emit_local_wake_receipt(root, item, *, kind_tag, reason, write_timeout=None, origin="send"):
    """AD7 (Decision 1.7 / N3): deliver 1 body-free receipt (no intent, no sender_endpoint) to local request_* sender.

    B (D89): a receipt from a recovery path (origin='recovery') may wake a local Claude sender once per original
    letter through its file hook; one parked synchronously at send time (origin='send') never does.
    """
    origin = "recovery" if origin == "recovery" else "send"
    if not isinstance(item, dict) or item.get("kind") not in ("message", "reply"):
        return None
    orig_id = item.get("id")
    if (not isinstance(orig_id, str) or not orig_id
            or orig_id.startswith("xdev-wake-notice-") or orig_id.startswith("xdev-report-")
            or item.get("communication_intent") not in ("request_reply", "request_action")
            or item.get("read_at") or item.get("withdrawn_at")):
        return None
    sender_ep = item.get("sender_endpoint")
    if (not isinstance(sender_ep, dict) or sender_ep.get("channel") == "tool_result"
            or not sender_ep.get("client") or not sender_ep.get("session")):
        return None
    devices = transport.directory(root)
    local_node = devices.node
    if not devices.same(sender_ep.get("device"), local_node):
        return None
    sender_chat = messages.normalize_participant({
        "device": local_node,
        "client": sender_ep["client"],
        "session": sender_ep["session"],
        **({k: sender_ep[k] for k in ("codex_home", "claude_home") if sender_ep.get(k)}),
    })
    event = "parked" if kind_tag == "parked" else "expired"
    notice_id = wake_notice_id(orig_id, event)
    exists = False
    try:
        with messages._database(root, write=False, timeout=write_timeout if write_timeout is not None else 10) as ro_mdb:
            exists = bool(ro_mdb.execute("SELECT 1 FROM messages WHERE id=?", (notice_id,)).fetchone())
        if not exists and write_timeout is not None:
            with messages._database(root, write=True, timeout=write_timeout) as probe_wdb:
                probe_wdb.execute("BEGIN IMMEDIATE")
                probe_wdb.rollback()
    except (OSError, ValueError, sqlite3.Error):
        if write_timeout is not None:
            return None
    if exists:
        # The stored body (and its origin) stays frozen; the wake below is idempotent and designation-checked.
        _wake_after_emit(root, notice_id, sender_chat, origin, write_timeout)
        return notice_id
    safe_reason = reason or ("parked_static" if event == "parked" else "recovery_window_ended")
    next_guidance = (
        f"Inspect the outgoing letter with xdev msg status {orig_id}; resolve the receiver setup or have the addressed chat read its inbox."
    )
    payload_obj = {
        "schema": AD7_WAKE_NOTICE_SCHEMA,
        "message_id": orig_id,
        "event": event,
        "reason": safe_reason,
        "next": next_guidance,
        "origin": origin,
    }
    envelope = {
        "envelope_version": 2,
        "kind": "receipt",
        "id": notice_id,
        "reply_to": orig_id,
        "from": local_node,
        "to": local_node,
        "subject": f"xdev wake notice - {safe_reason}"[:96],
        "recipient_identity": sender_chat,
        "text": json.dumps(payload_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    }
    try:
        messages.handle(root, "deliver", envelope)
    except (OSError, ValueError, sqlite3.Error):
        return None
    _wake_after_emit(root, notice_id, sender_chat, origin, write_timeout)
    return notice_id


def _result(identifier, status, **fields):
    out = {"id": identifier, "status": status, "scheduled": status == "pending"}
    if status in ("parked_static", "notice_due"):
        out["static"] = True
        out["parked"] = True
    out.update({k: v for k, v in fields.items() if v is not None})
    return out


def _stored(root, notice, route, peer, *, allow_one_way=False, write_fence=False, deadline=None):
    """Inspect the recipient's committed immutable envelope. This does not record a reader."""
    if deadline is not None and time.monotonic() >= deadline:
        raise sqlite3.OperationalError("wake_recovery deadline exceeded")
    if write_fence:
        with messages._database(root, write=True) as fence_db:
            fence_db.execute("BEGIN IMMEDIATE")
            fence_db.rollback()
    identifier = notice["id"]
    item = messages.handle(root, "wait", {"id": identifier, "timeout": 0}).get("message")
    if not item or item.get("content_archived") or item.get("withdrawn_at"):
        return None, "no_live_letter"
    if item.get("kind") not in ("message", "reply"):
        return None, "no_recovery_requested"
    if item.get("communication_intent") in ("inform", "invite") and not allow_one_way:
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
    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise sqlite3.OperationalError("wake_recovery deadline exceeded")
        ro_timeout = min(2.0, max(0.1, rem))
    else:
        ro_timeout = None
    with messages._database(root, write=False, timeout=ro_timeout) as db:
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


def _definite_non_write(native, scope):
    if (scope != "unknown" or not isinstance(native, dict)
            or native.get("ok") is True
            or any(native.get(key) is True for key in WRITE_EVIDENCE)):
        return False
    outcome = native.get("outcome")
    if outcome in {"not_submitted", "refused_before_write", "stopped_before_write"}:
        return True
    if native.get("submitted") is False and outcome != "unknown":
        return True
    return False


def _rejected(native, mode, scope):
    status = native.get("status")
    if (scope != "unknown" or not isinstance(status, str) or status not in REJECTIONS
            or native.get("outcome") == "unknown" or any(native.get(key) is True for key in WRITE_EVIDENCE)):
        return False
    return mode == "idle_only" if status == "deferred_in_inbox" else native.get("ok") is not True


def _now():
    return time.time()


def _has_claim_until(raw_result):
    if not raw_result:
        return False
    try:
        parsed = json.loads(raw_result)
        return isinstance(parsed, dict) and "claim_until" in parsed
    except (ValueError, TypeError):
        return False


def _claim_expiry(due_val, raw_result):
    return float(due_val) if _has_claim_until(raw_result) else (float(due_val) + CLAIM_LEASE_SECONDS)


def _recovered_placement(identifier, raw):
    """Recover only the placement of this letter. Older results can omit id/status."""
    try:
        result = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if (not isinstance(result, dict) or result.get("id", identifier) != identifier
            or result.get("status", "wake_accepted") != "wake_accepted"):
        return None
    receipt = result.get("delivery_receipt")
    scope = receipt.get("scope") if isinstance(receipt, dict) else None
    return scope if scope in ("current_turn", "next_turn", "original_session") else None


def _check_wakes_row_for_legacy(db, identifier):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='wakes'").fetchone():
        cols = {c[1] for c in db.execute("PRAGMA table_info(wakes)")}
        res_expr = "result" if "result" in cols else "NULL"
        old = db.execute(f"SELECT state,due,{res_expr} FROM wakes WHERE id=?", (identifier,)).fetchone()
        if old and old[0] == "wake_accepted":
            # A contradictory payload cannot certify admission, but still bars a second host call.
            # A state-only legacy journal retains its original deduplication semantics.
            if old[2] is not None and _recovered_placement(identifier, old[2]) is None:
                return "unknown"
            return "accepted"
        if old and old[0] in {"claimed", "suppressed", "wake_unconfirmed"}:
            return "reserved" if (old[0] == "claimed" and _claim_expiry(old[1], old[2]) > _now()) else "unknown"
    return None


def _legacy_admission(root, row, identifier, source, *, intent=None):
    """Consult pre-upgrade journals only to suppress a wake, never to grant one."""
    from src.adapters import mail_arrival
    if intent is None:
        try:
            intent = row["communication_intent"]
        except (KeyError, IndexError, TypeError):
            intent = None
    # Non-busy aux-journal errors (corrupt, CANTOPEN, READONLY*) propagate as in 1.1.4 (base wr:331-395): reporting a persistent fault as "busy" would, after M1 ①, keep recovery polling for 24 h under a false cause.
    try:
        if mail_arrival.host_accepted(root, row["seq"], identifier, row["received_at"]):
            return "accepted"
    except sqlite3.Error as err:
        if _busy(err):
            return "ledger_busy"
        raise
    # Each entry point may already hold a provisional slot in its own earlier journal.
    if source != "relay":
        relay = Path(root) / "state/session-relay.sqlite3"
        if relay.is_file():
            try:
                with closing(sqlite3.connect(relay.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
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
            except sqlite3.Error as err:
                if _busy(err):
                    return "ledger_busy"
                raise
    if source != "recovery" and _path(root).is_file():
        is_one_way = intent in {"inform", "invite"}
        if is_one_way:
            deadline = time.monotonic() + 3.5
            while True:
                rem = deadline - time.monotonic()
                try:
                    with closing(_ro_open(root, timeout=min(0.1, max(0.02, rem)), ignore_recent_busy=True)) as db:
                        w_out = _check_wakes_row_for_legacy(db, identifier)
                        if w_out is not None:
                            return w_out
                    break
                except sqlite3.OperationalError:
                    rem2 = deadline - time.monotonic()
                    if rem2 <= 0.02:
                        return "ledger_busy"
                    time.sleep(min(0.08, rem2))
                except (OSError, ValueError, sqlite3.Error):
                    return "unknown"
        else:
            try:
                with closing(_ro_open(root, timeout=1.0, ignore_recent_busy=True)) as db:
                    w_out = _check_wakes_row_for_legacy(db, identifier)
                    if w_out is not None:
                        return w_out
            except sqlite3.OperationalError:
                return "ledger_busy"
            except (OSError, ValueError, sqlite3.Error):
                return "unknown"
    if source != "github":
        journal = Path(root) / "state/github-mail.sqlite3"
        if journal.is_file():
            try:
                with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='host_arrivals'").fetchone():
                        if db.execute("SELECT 1 FROM host_arrivals WHERE seq=? AND state IN ('accepted','unknown')",
                                      (row["seq"],)).fetchone():
                            # Old hosts did not retain an exact message ID for all acknowledgements.
                            return "unknown"
            except sqlite3.Error as err:
                if _busy(err):
                    return "ledger_busy"
                raise
    return None


def reserve_admission(root, identifier, *, source="relay"):
    """Reserve one host invocation across all authorized routes for this committed inbox row."""
    pre_row = None
    can_precheck_legacy = False
    inbox_path = Path(root) / "state/messages.sqlite3"
    if inbox_path.is_file():
        try:
            with messages._database(root, write=False) as ro_db:
                tables = {r[0] for r in ro_db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "messages" in tables:
                    mcols = {c[1] for c in ro_db.execute("PRAGMA table_info(messages)")}
                    if {"seq", "received_at", "withdrawn_at", "archive_digest", "kind", "communication_intent"} <= mcols:
                        pre_row = ro_db.execute(
                            "SELECT seq,received_at,withdrawn_at,archive_digest,kind,communication_intent FROM messages WHERE id=?",
                            (identifier,),
                        ).fetchone()
                        if not pre_row or pre_row["withdrawn_at"] or pre_row["archive_digest"] or pre_row["kind"] == "receipt":
                            return None, "unknown"
                        pre_prior = (
                            ro_db.execute("SELECT state,started,token FROM host_admissions WHERE seq=?", (pre_row["seq"],)).fetchone()
                            if "host_admissions" in tables else None
                        )
                        if pre_prior is not None and pre_prior["state"] != "reserved":
                            return None, pre_prior["state"]
                        if pre_prior is None:
                            can_precheck_legacy = True
        except sqlite3.Error:
            can_precheck_legacy = False

    prechecked_legacy = False
    if can_precheck_legacy:
        pre_legacy = _legacy_admission(root, pre_row, identifier, source)
        prechecked_legacy = True
        if pre_legacy is not None:
            return None, pre_legacy

    with messages._database(root) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS host_admissions(
            seq INTEGER PRIMARY KEY, token TEXT NOT NULL, state TEXT NOT NULL, started REAL NOT NULL,
            placement TEXT)""")
        row = db.execute(
            "SELECT seq,received_at,withdrawn_at,archive_digest,kind,communication_intent FROM messages WHERE id=?",
            (identifier,),
        ).fetchone()
        if not row or row["withdrawn_at"] or row["archive_digest"] or row["kind"] == "receipt":
            return None, "unknown"
        prior = db.execute("SELECT state,started,token FROM host_admissions WHERE seq=?", (row["seq"],)).fetchone()
        if prior and prior["state"] == "reserved" and _known_unwritten(root, identifier, prior["token"]):
            # The previous worker recorded its definite pre-host failure. This
            # is no permission to send: consult every other normal gate below.
            db.execute("DELETE FROM host_admissions" + _OWNED, (identifier, prior["token"]))
            prior = None
        if prior:
            # A crashed or unreachable writer may already have started a turn. Never steal its claim.
            state = prior["state"]
            if state == "reserved" and prior["started"] + 120 <= time.time():
                state = "unknown"
            return None, state
        if not prechecked_legacy:
            legacy = _legacy_admission(root, row, identifier, source)
            if legacy is not None:
                return None, legacy
        elif source != "recovery" and _path(root).is_file():
            try:
                with closing(_ro_open(root, timeout=0.1, ignore_recent_busy=True)) as wdb:
                    w_conflict = _check_wakes_row_for_legacy(wdb, identifier)
            except sqlite3.Error:
                return None, "ledger_busy"
            except (OSError, ValueError):
                return None, "unknown"
            if w_conflict is not None:
                return None, w_conflict
        token = uuid4().hex
        db.execute("INSERT INTO host_admissions(seq,token,state,started) VALUES (?,?,?,?)",
                   (row["seq"], token, "reserved", time.time()))
        return token, "reserved"


_OWNED = " WHERE seq=(SELECT seq FROM messages WHERE id=?) AND token=? AND state='reserved'"


def _known_unwritten(root, identifier, token):
    path = _path(root)
    if not path.is_file():
        return False
    try:
        with closing(_ro_open(root, timeout=0)) as db:
            proof = db.execute("SELECT unwritten_token FROM wakes WHERE id=?", (identifier,)).fetchone()
            return bool(proof and proof[0] == token)
    except (OSError, ValueError, sqlite3.Error):
        return False  # An older, busy or unavailable ledger cannot clear a reservation.


def _release_unwritten(root, proofs):
    # Cleanup is optional housekeeping and can wait for the next actual retry
    # or mailbox event. Do not hold the normal mailbox migration/write timeout.
    path = root / "state/messages.sqlite3"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=0)) as db, db:
        db.executemany("DELETE FROM host_admissions" + _OWNED, proofs)


def finish_admission(root, identifier, token, status, *, scope="original_session"):
    """Only the owning invocation can release a definite non-write or record a final outcome."""
    if (status not in {"not_submitted", "unknown", "accepted"}
            or (status == "accepted" and scope not in {"original_session", "current_turn", "next_turn"})):
        raise ValueError("Unknown host admission outcome")
    with messages._database(root) as db, db:
        if status == "not_submitted":
            db.execute("DELETE FROM host_admissions" + _OWNED, (identifier, token))
        else:
            db.execute("UPDATE host_admissions SET state=?,placement=?" + _OWNED,
                       (status, scope if status == "accepted" else None, identifier, token))


def native_admission_state(native, mode, scope):
    if scope in {"current_turn", "next_turn", "original_session"}:
        return "accepted"
    if _rejected(native, mode, scope) or _definite_non_write(native, scope):
        return "not_submitted"
    return "unknown"


def _inspect_expired_receipt_need(root, wid, *, timeout=0.15):
    """Return (already_done_or_not_needed: bool, item_or_none: dict | None, mailbox_busy: bool)."""
    notice_id = wake_notice_id(wid, "expired")
    try:
        with messages._database(root, write=False, timeout=timeout) as ro_mdb:
            if ro_mdb.execute("SELECT 1 FROM messages WHERE id=?", (notice_id,)).fetchone():
                return True, None, False
    except sqlite3.Error:
        return False, None, True
    except (OSError, ValueError):
        return False, None, False
    try:
        item = messages.handle(root, "wait", {"id": wid, "timeout": 0}).get("message")
    except sqlite3.Error:
        return False, None, True
    except (OSError, ValueError):
        return False, None, False
    if not isinstance(item, dict) or item.get("kind") not in ("message", "reply"):
        return True, None, False
    if (item.get("communication_intent") not in ("request_reply", "request_action")
            or item.get("read_at") or item.get("withdrawn_at")):
        return True, None, False
    sender_ep = item.get("sender_endpoint")
    if (not isinstance(sender_ep, dict) or sender_ep.get("channel") == "tool_result"
            or not sender_ep.get("client") or not sender_ep.get("session")):
        return True, None, False
    devices = transport.directory(root)
    if not devices.same(sender_ep.get("device"), devices.node):
        return True, None, False
    return False, item, False


def _expired_receipt_already_delivered_or_not_needed(root, wid):
    """v1.3 §4.3.4: read-only check before deleting an expired request_* wakes row."""
    done, _item, _busy_flag = _inspect_expired_receipt_need(root, wid)
    return done


def _extract_static_reason(r_col, res_col):
    r_code = r_col
    if not r_code and res_col:
        try:
            parsed = json.loads(res_col)
            if isinstance(parsed, dict):
                r_code = parsed.get("static_reason")
        except ValueError:
            r_code = None
    return r_code


def _prune_wakes_local_only(db, now):
    """Pure single-DB local pruning inside wake-recovery write lock (0 messages.sqlite3 accesses)."""
    cols = {col[1] for col in db.execute("PRAGMA table_info(wakes)")}
    has_unwritten = "unwritten_token" in cols
    has_reason = "reason" in cols
    has_notice_only = "notice_only" in cols
    sel = (
        f"SELECT id, state, {'reason' if has_reason else 'NULL'}, result, "
        f"{'COALESCE(notice_only,0)' if has_notice_only else '0'}, "
        f"{'unwritten_token' if has_unwritten else 'NULL'} "
        "FROM wakes WHERE expires<=? ORDER BY expires,id"
    )
    expired_unwritten = []
    expired_candidates = []
    deletable_ids = []
    keep_expired_ids = []
    for wid, w_state, r_col, res_col, n_only, unw_tok in db.execute(sel, (now,)).fetchall():
        r_code = _extract_static_reason(r_col, res_col)
        if unw_tok is not None:
            if len(expired_unwritten) < 16:
                expired_unwritten.append((wid, unw_tok, bool(n_only), w_state, r_code))
            continue
        if n_only or w_state not in ("pending", "claimed", "parked_static", "expired"):
            deletable_ids.append((wid,))
            continue
        if w_state != "expired":
            keep_expired_ids.append((wid,))
        if len(expired_candidates) < 16:
            expired_candidates.append((wid, r_code or "recovery_window_ended"))
    if keep_expired_ids:
        db.executemany("UPDATE wakes SET state='expired', result=NULL WHERE id=?", keep_expired_ids)
    if deletable_ids:
        db.executemany("DELETE FROM wakes WHERE id=?", deletable_ids)
    return expired_unwritten, expired_candidates


def _finalize_pruned_outside_lock(root, expired_unwritten, expired_candidates):
    """Finalize unwritten_token cleanup and AD7 expired receipts strictly outside wake-recovery lock (5d)."""
    all_candidates = list(expired_candidates or ())
    if expired_unwritten:
        proofs = [(wid, unw_tok) for wid, unw_tok, *_ in expired_unwritten]
        released_ok = False
        try:
            _release_unwritten(root, proofs)
            released_ok = True
        except (OSError, sqlite3.Error):
            released_ok = False
        if released_ok and _path(root).is_file():
            dl = time.monotonic() + 0.15
            try:
                with closing(_open(root, deadline=dl)) as db, db:
                    _begin_immediate_and_schema(db, dl)
                    for wid, unw_tok, n_only, w_state, r_code in expired_unwritten:
                        if n_only or w_state not in ("pending", "claimed", "parked_static", "expired"):
                            db.execute("DELETE FROM wakes WHERE id=? AND unwritten_token=?", (wid, unw_tok))
                        else:
                            changed = db.execute(
                                "UPDATE wakes SET state='expired', result=NULL, unwritten_token=NULL "
                                "WHERE id=? AND unwritten_token=?",
                                (wid, unw_tok),
                            ).rowcount
                            if changed and len(all_candidates) < 32:
                                all_candidates.append((wid, r_code or "recovery_window_ended"))
            except (OSError, ValueError, sqlite3.Error):
                pass

    if not all_candidates:
        return

    confirmed_deletes = []
    seen_ids = set()
    for wid, exp_reason in all_candidates[:32]:
        if wid in seen_ids:
            continue
        seen_ids.add(wid)
        confirmed, exp_item, mbox_busy = _inspect_expired_receipt_need(root, wid, timeout=0.05)
        if mbox_busy:
            break
        if not confirmed and exp_item is not None:
            try:
                nid = _emit_local_wake_receipt(root, exp_item, kind_tag="expired", reason=exp_reason, write_timeout=0.08,
                                               origin="recovery")
                if nid is None:
                    break
                confirmed = True
            except Exception:
                continue
        if confirmed:
            confirmed_deletes.append((wid,))

    if confirmed_deletes and _path(root).is_file():
        dl = time.monotonic() + 0.15
        try:
            with closing(_open(root, deadline=dl)) as db, db:
                _begin_immediate_and_schema(db, dl)
                cols = {c[1] for c in db.execute("PRAGMA table_info(wakes)")}
                unw_clause = " AND unwritten_token IS NULL" if "unwritten_token" in cols else ""
                db.executemany(
                    f"DELETE FROM wakes WHERE id=? AND state='expired'{unw_clause}",
                    confirmed_deletes,
                )
        except (OSError, ValueError, sqlite3.Error):
            pass


def _prune_wakes(root, db, now):
    """Compatibility entry point delegating to pure single-DB local-only pruning."""
    _, expired_candidates = _prune_wakes_local_only(db, now)
    return expired_candidates


def _emit_expired_receipts(root, expired_pairs):
    _finalize_pruned_outside_lock(root, [], expired_pairs)


def cancel_on_read(root, identifier, *, timeout=0.15):
    """RR7-F4: cancel parked_static/notice_due wakes row after session-scoped msg read closes messages.sqlite3."""
    if not identifier or not _path(root).is_file():
        return False
    deadline = time.monotonic() + timeout
    try:
        try:
            with closing(_ro_open(root, timeout=min(0.03, timeout), ignore_recent_busy=True)) as rdb:
                if not rdb.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wakes'").fetchone():
                    return False
                if not rdb.execute(
                    "SELECT 1 FROM wakes WHERE id=? AND state IN ('parked_static','notice_due')",
                    (identifier,),
                ).fetchone():
                    return False
        except sqlite3.OperationalError:
            pass
        with closing(_open(root, deadline=deadline)) as db, db:
            _begin_immediate_and_schema(db, deadline)
            cols = {c[1] for c in db.execute("PRAGMA table_info(wakes)")}
            unw_clause = " AND unwritten_token IS NULL" if "unwritten_token" in cols else ""
            changed = db.execute(
                "UPDATE wakes SET state='already_read', result=NULL "
                f"WHERE id=? AND state IN ('parked_static','notice_due'){unw_clause}",
                (identifier,),
            ).rowcount
            return bool(changed)
    except (OSError, ValueError, sqlite3.Error):
        return False


def remember(root, notice, native, *, route, peer=None, admission_conflict=False, ledger_busy=False):
    """Observe an existing native attempt after route authorization. Never initiate delivery here."""
    identifier = notice.get("id") if isinstance(notice, dict) else None
    if not identifier or route not in ROUTES or not isinstance(native, dict):
        return _result(identifier, "unverified")
    remember_deadline = time.monotonic() + 10.0
    try:
        conflict = admission_conflict is True and native == {"status": "native_not_attempted_conflict", "submitted": False}
        prelim_static = None if conflict else static_wake_reason(native)
        hook_backlog = True if native.get("error_code") in {"CLAUDE_HOOK_ENGINE_EXITED", "CLAUDE_HOOK_NOT_STARTED"} else None
        item, stop = _stored(root, notice, route, peer, allow_one_way=bool(prelim_static), deadline=remember_deadline)
        if stop:
            if stop in {"already_read", "no_live_letter", "recipient_reported"} and _path(root).is_file():
                try:
                    with closing(_open(root, deadline=remember_deadline)) as db, db:
                        _begin_immediate_and_schema(db, remember_deadline)
                        db.execute("UPDATE wakes SET state='suppressed', result=NULL WHERE id=? AND state IN ('pending','claimed','parked_static','notice_due')",
                                   (identifier,))
                except (OSError, ValueError, sqlite3.Error):
                    pass
            if ledger_busy and stop == "no_recovery_requested":
                return _result(identifier, "unverified", hook_backlog=hook_backlog)
            return _result(identifier, stop, hook_backlog=hook_backlog)
        expires = datetime.fromisoformat(item["received_at"]).timestamp() + WINDOW
        now = _now()
        if expires <= now:
            return _result(identifier, "expired")
        mode = _mode(item, notice)
        scope = _receipt(native, notice, mode)["scope"]
        is_one_way = item.get("communication_intent") in ("inform", "invite")
        static_reason = None
        if not conflict and scope == "unknown" and (_rejected(native, mode, scope) or _definite_non_write(native, scope)):
            static_reason = prelim_static
        if static_reason:
            if is_one_way:
                # Decision 1.4 (N1): inform/invite parks ONLY when file_hook_eligible AND static_reason is on file-hook route!
                one_way_hook_parkable = False
                if notice.get("client") == "claude" and static_reason in FILE_HOOK_STATIC_REASONS:
                    from src.adapters import claude_file_hook
                    one_way_hook_parkable = claude_file_hook.file_hook_eligible(
                        item, notice["session"], notice.get("claude_home"), root=root
                    )
                if not one_way_hook_parkable:
                    return _result(
                        identifier, "no_recovery_requested",
                        static=True, parked=False, static_reason=static_reason, hook_backlog=hook_backlog,
                    )
            state = "parked_static"
            notice_only = 1 if is_one_way else 0
            meta = json.dumps({"static": True, "parked": True, "static_reason": static_reason,
                               "notice_only": bool(notice_only), "xdev_version": _current_xdev_version()},
                              sort_keys=True)
        elif is_one_way:
            if ledger_busy:
                return _result(identifier, "unverified", hook_backlog=hook_backlog)
            return _result(identifier, "no_recovery_requested", hook_backlog=hook_backlog)
        elif conflict or _rejected(native, mode, scope):
            state = "pending"
            notice_only = 0
            meta = None
        else:
            state = "suppressed"
            notice_only = 0
            meta = None
        expired_unwritten, expired_candidates = [], []
        with closing(_open(root, deadline=remember_deadline)) as db, db:
            _begin_immediate_and_schema(db, remember_deadline)
            _sync_version_rearm(db, now)
            if (remember_deadline - time.monotonic()) >= 0.5:
                expired_unwritten, expired_candidates = _prune_wakes_local_only(db, now)
            db.execute(
                "INSERT OR IGNORE INTO wakes(id,route,peer,notice,state,due,expires,result,reason,notice_only) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (identifier, route, item["from"], json.dumps(notice, sort_keys=True),
                 state, now, expires, meta, static_reason, notice_only),
            )
            # Rule 3: Positive or ambiguous admission evidence from ANY authorized route closes pending/claimed/parked_static/notice_due.
            if state == "suppressed":
                db.execute("UPDATE wakes SET state='suppressed', result=NULL WHERE id=? AND state IN ('pending','claimed','parked_static','notice_due')",
                           (identifier,))
            elif state == "pending":
                # Rule 1: Any authorized recoverable route upgrades an earlier parked_static (notice_only=0) row to pending.
                db.execute(
                    "UPDATE wakes SET state='pending',route=?,peer=?,notice=?,due=?,result=NULL,reason=NULL,notice_only=0 "
                    "WHERE id=? AND state='parked_static' AND COALESCE(notice_only,0)=0",
                    (route, item["from"], json.dumps(notice, sort_keys=True), now, identifier),
                )
            # Rule 2: A static result never downgrades an already pending or claimed row to parked_static.
            row = db.execute("SELECT state,result,reason,notice_only FROM wakes WHERE id=?", (identifier,)).fetchone()
        # Strict COMMIT atomic boundary (CR8-4 / Q3.4): once wakes txn committed, NEVER degrade to 'unverified'.
        committed_state = row["state"]
        committed_result = row["result"]
        committed_reason = row["reason"]
        committed_notice_only = bool(row["notice_only"])
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return _result(identifier, "unverified")

    saved_reason = committed_reason or static_reason
    if committed_state == "parked_static" and committed_result:
        try:
            saved_reason = json.loads(committed_result).get("static_reason") or saved_reason
        except Exception:
            pass
    if expired_unwritten or expired_candidates:
        try:
            _finalize_pruned_outside_lock(root, expired_unwritten, expired_candidates)
        except Exception:
            pass
    if committed_state == "parked_static" and not is_one_way:
        try:
            _emit_local_wake_receipt(root, item, kind_tag="parked", reason=saved_reason)
        except Exception:
            pass
    return _result(
        identifier,
        committed_state,
        static_reason=saved_reason if committed_state == "parked_static" else None,
        notice_only=committed_notice_only if committed_state == "parked_static" else None,
        hook_backlog=hook_backlog,
    )


def _probe_target_state(root, notice, *, item=None, describe_only=False):
    """Evaluate readiness and classify whether a persistent obstacle is still in STATIC_DIAGNOSTIC_MAP."""
    client, session = notice["client"], notice["session"]
    if client == "claude":
        from src.adapters import claude
        profile = notice.get("claude_home")
        if item is None and notice.get("id"):
            item = messages.handle(root, "wait", {"id": notice["id"], "timeout": 0}).get("message")
        channel_ok = claude.channel_eligible(item, session, profile, root=root)
        queue = channel_ok or claude.file_hook_eligible(item, session, profile, root=root)
        probe = claude.route_readiness(
            root, session, profile, allow_queue=queue,
            in_delivery_process=True, allow_recovery=not describe_only, allow_channel=channel_ok,  # P4 (1)
        )
        if probe["state"] == "ready":
            return True, None
        s_reason = classify_readiness_probe(root, "claude", session, profile, probe, allow_queue=queue)
        return False, s_reason
    return bool(_ready(root, notice, item=item)), None


def _rearm_throttle_meta_key(client, session, profile=None):
    raw = json.dumps([client, session, messages.profile_key(profile) if profile else ""], separators=(",", ":"))
    return "rearm_throttle:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def rearm_session_bounded(root, client, session, *, profile=None, timeout=0.25, rate_limit_seconds=0.0,
                          read_only_dispatch=False, touch_pulse=True, deadline=None):
    """Decision 1.6 (N4) + v1.3 §4.3.6: session-scoped all-reason bounded rearm with worker_meta 60s throttle."""
    path = _path(root)
    if not path.is_file():
        return 0
    if deadline is not None and time.monotonic() >= deadline:
        return 0
    now = _now()
    throttle_key = _rearm_throttle_meta_key(client, session, profile)
    cur_ver = _current_xdev_version()
    need_ver_sync = False
    try:
        ro_t = min(0.2, timeout if deadline is None else max(0.05, deadline - time.monotonic()))
        with closing(_ro_open(root, timeout=ro_t)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "wakes" not in tables:
                return 0
            if "worker_meta" in tables:
                if rate_limit_seconds > 0:
                    trow = db.execute("SELECT updated_at FROM worker_meta WHERE key=?", (throttle_key,)).fetchone()
                    if trow and trow[0] is not None and (now - float(trow[0])) < rate_limit_seconds:
                        return 0
                vrow = db.execute("SELECT value FROM worker_meta WHERE key='last_xdev_version'").fetchone()
                need_ver_sync = bool(cur_ver and (not vrow or vrow[0] != cur_ver))
            cols = {c[1] for c in db.execute("PRAGMA table_info(wakes)")}
            sel = ("SELECT id,notice,result,reason,COALESCE(notice_only,0) AS notice_only "
                   "FROM wakes WHERE state IN ('parked_static', 'notice_due') AND expires>?"
                   if {"reason", "notice_only"} <= cols else
                   "SELECT id,notice,result,NULL AS reason,0 AS notice_only "
                   "FROM wakes WHERE state IN ('parked_static', 'notice_due') AND expires>?")
            rows = db.execute(sel, (now,)).fetchall()
    except (OSError, ValueError, sqlite3.Error):
        return 0
    if not rows:
        return 0

    matched_rows = []
    for row in rows:
        try:
            notice = json.loads(row["notice"])
        except ValueError:
            continue
        if notice.get("client") == client and notice.get("session") == session:
            matched_rows.append((row, notice))
    if not matched_rows:
        return 0

    from src.adapters import claude_file_hook
    suppressed_ids = []
    pending_ids = []
    repark_updates = []
    for row, notice in matched_rows:
        if deadline is not None and time.monotonic() >= deadline:
            break
        meta = {}
        if row["result"]:
            try:
                meta = json.loads(row["result"])
            except ValueError:
                meta = {}
        r_code = row["reason"] or meta.get("static_reason")
        is_n_only = bool(row["notice_only"])
        if is_n_only:
            if read_only_dispatch:
                slot = claude_file_hook.lookup_slot(root, session, claude_home=notice.get("claude_home"), in_delivery_process=True)
                if slot.get("state") == "ready":
                    suppressed_ids.append(row["id"])
            else:
                out = claude_file_hook.deliver_notice_only(
                    root, row["id"], session, claude_home=notice.get("claude_home"), touch_pulse=touch_pulse
                )
                if out.get("ok"):
                    suppressed_ids.append(row["id"])
            continue
        ver_cleared = (
            r_code == "host_contract_changed"
            and (need_ver_sync or (meta.get("xdev_version") and meta["xdev_version"] != cur_ver))
        )
        try:
            is_ready, probe_static = _probe_target_state(root, notice, describe_only=True)
        except Exception:
            is_ready, probe_static = False, r_code
        if is_ready or (probe_static is None and (ver_cleared or r_code != "host_contract_changed")):
            pending_ids.append(row["id"])
        elif probe_static and probe_static != r_code:
            repark_updates.append((row["id"], probe_static))

    if read_only_dispatch:
        if suppressed_ids or pending_ids:
            if rate_limit_seconds > 0:
                try:
                    with closing(_open(root, timeout=min(0.25, timeout))) as wdb, wdb:
                        wdb.execute("BEGIN IMMEDIATE")
                        wdb.execute("INSERT OR REPLACE INTO worker_meta VALUES (?,?,?)", (throttle_key, str(now), now))
                except (OSError, ValueError, sqlite3.Error):
                    return 0
            from src.runtime import wake_worker
            wake_worker.dispatch_rearm_detached(root)
            return len(suppressed_ids) + len(pending_ids)
        return 0

    if not suppressed_ids and not pending_ids and not repark_updates:
        return 0
    if deadline is not None and time.monotonic() >= deadline:
        return 0
    changed = 0
    try:
        eff_t = min(0.25, timeout if deadline is None else max(0.05, deadline - time.monotonic()))
        with closing(_open(root, timeout=eff_t)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if rate_limit_seconds > 0 and (suppressed_ids or pending_ids):
                db.execute("INSERT OR REPLACE INTO worker_meta VALUES (?,?,?)", (throttle_key, str(now), now))
            for wid in suppressed_ids:
                changed += db.execute(
                    "UPDATE wakes SET state='suppressed',result=? WHERE id=? AND state IN ('parked_static','notice_due')",
                    (json.dumps({"status": "suppressed", "notice_only_delivered": True}), wid),
                ).rowcount
            for wid in pending_ids:
                changed += db.execute(
                    "UPDATE wakes SET state='pending',due=?,result=NULL WHERE id=? AND state='parked_static' AND COALESCE(notice_only,0)=0",
                    (now, wid),
                ).rowcount
            for wid, new_static in repark_updates:
                meta = json.dumps({"static": True, "parked": True, "static_reason": new_static,
                                   "notice_only": False, "xdev_version": cur_ver}, sort_keys=True)
                db.execute(
                    "UPDATE wakes SET state='parked_static',reason=?,result=? WHERE id=? AND state='parked_static'",
                    (new_static, meta, wid),
                )
    except (OSError, ValueError, sqlite3.Error):
        return 0
    if pending_ids:
        from src.runtime import wake_worker
        wake_worker.resume(root)
    return changed


def deliver_parked_notices_for_session(root, session, *, timeout=0.25, deadline=None):
    """SessionStart --check-backlog bounded all-reason session rearm (Decision 1.6 / N4 & v1.3-C5)."""
    return rearm_session_bounded(root, "claude", session, timeout=timeout, touch_pulse=False, deadline=deadline)


def has_parked_ambiguous_readonly(root, *, client=None, session=None):
    path = _path(root)
    if not path.is_file():
        return False
    try:
        with closing(_ro_open(root, timeout=0.1)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wakes'").fetchone():
                return False
            rows = db.execute("SELECT notice,reason,result FROM wakes WHERE state='parked_static' AND expires>?",
                              (_now(),)).fetchall()
        for row in rows:
            r_code = row["reason"] if "reason" in row.keys() else None
            if not r_code and row["result"]:
                try:
                    r_code = json.loads(row["result"]).get("static_reason")
                except ValueError:
                    r_code = None
            if r_code != "ambiguous_file_hook_profile":
                continue
            notice = json.loads(row["notice"])
            if (client is None or notice.get("client") == client) and (session is None or notice.get("session") == session):
                return True
    except (OSError, ValueError, sqlite3.Error):
        return False
    return False


def rearm_all_eligible(root, *, timeout=0.25, trigger_worker=True):
    """Root-only detached/async re-arm: delivers ready notice_only rows directly (never pending!) and flips cleared request_* rows."""
    path = _path(root)
    if not path.is_file():
        return 0
    now = _now()
    cur_ver = _current_xdev_version()
    need_ver_sync = False
    try:
        with closing(_ro_open(root, timeout=timeout)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "wakes" not in tables:
                return 0
            if "worker_meta" in tables:
                vrow = db.execute("SELECT value FROM worker_meta WHERE key='last_xdev_version'").fetchone()
                need_ver_sync = bool(cur_ver and (not vrow or vrow[0] != cur_ver))
            cols = {c[1] for c in db.execute("PRAGMA table_info(wakes)")}
            sel = ("SELECT id,notice,result,reason,COALESCE(notice_only,0) AS notice_only "
                   "FROM wakes WHERE state IN ('parked_static','notice_due') AND expires>?"
                   if {"reason", "notice_only"} <= cols else
                   "SELECT id,notice,result,NULL AS reason,0 AS notice_only "
                   "FROM wakes WHERE state='parked_static' AND expires>?")
            rows = db.execute(sel, (now,)).fetchall()
    except (OSError, ValueError, sqlite3.Error):
        return 0

    from src.adapters import claude_file_hook
    ids_to_rearm = []
    suppressed_notice_ids = []
    for row in rows:
        try:
            notice = json.loads(row["notice"])
        except ValueError:
            continue
        if bool(row["notice_only"]):
            if notice.get("client") == "claude":
                out = claude_file_hook.deliver_notice_only(
                    root, row["id"], notice["session"], claude_home=notice.get("claude_home")
                )
                if out.get("ok"):
                    suppressed_notice_ids.append(row["id"])
            continue
        meta = {}
        if row["result"]:
            try:
                meta = json.loads(row["result"])
            except ValueError:
                meta = {}
        r_code = (row["reason"] if "reason" in row.keys() and row["reason"] else None) or meta.get("static_reason")
        ver_cleared = (
            r_code == "host_contract_changed"
            and (need_ver_sync or (meta.get("xdev_version") and meta["xdev_version"] != cur_ver))
        )
        try:
            is_ready, probe_static = _probe_target_state(root, notice, describe_only=True)
        except Exception:
            is_ready, probe_static = False, r_code
        if is_ready or ver_cleared or (probe_static is None and r_code != "host_contract_changed"):
            ids_to_rearm.append(row["id"])

    if not ids_to_rearm and not suppressed_notice_ids and not need_ver_sync:
        return 0

    rearmed = 0
    has_pending = False
    try:
        with closing(_open(root, timeout=timeout)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            ver_cnt = _sync_version_rearm(db, now)
            rearmed += ver_cnt
            if ver_cnt:
                has_pending = True
            for wid in suppressed_notice_ids:
                rearmed += db.execute(
                    "UPDATE wakes SET state='suppressed', result=? WHERE id=? AND state IN ('parked_static','notice_due')",
                    (json.dumps({"status": "suppressed", "notice_only_delivered": True}), wid),
                ).rowcount
            for wid in ids_to_rearm:
                cnt = db.execute(
                    "UPDATE wakes SET state='pending', due=?, result=NULL "
                    "WHERE id=? AND state='parked_static' AND COALESCE(notice_only,0)=0",
                    (now, wid),
                ).rowcount
                rearmed += cnt
                if cnt:
                    has_pending = True
    except (OSError, ValueError, sqlite3.Error):
        return 0
    if has_pending and trigger_worker:
        from src.runtime import wake_worker
        wake_worker.resume(root)
    return rearmed


def rearm_static(root, *, client=None, session=None, profile=None, session_set=None,
                 ancestors=None, retired_only=False, timeout=0.25, trigger_worker=True):
    """Targeted event-driven re-arm matching (client, session, claude_home, reason); notice_only rows use notice_due/direct notice, NEVER pending."""
    path = _path(root)
    if not path.is_file():
        return 0
    now = _now()
    norm_prof = messages.profile_key(profile) if profile is not None else None
    norm_anc = {messages.profile_key(p) for p in (ancestors or ()) if p}
    rearmed = 0
    notice_candidates = []
    try:
        with closing(_open(root, timeout=timeout)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rearmed += _sync_version_rearm(db, now)
            rows = db.execute(
                "SELECT id,notice,result,reason,COALESCE(notice_only,0) AS notice_only "
                "FROM wakes WHERE state='parked_static' AND expires>?",
                (now,),
            ).fetchall()
            for row in rows:
                try:
                    notice = json.loads(row["notice"])
                except ValueError:
                    continue
                if client is not None and notice.get("client") != client:
                    continue
                if session is not None and notice.get("session") != session:
                    continue
                meta = {}
                if row["result"]:
                    try:
                        meta = json.loads(row["result"])
                    except ValueError:
                        meta = {}
                r_code = (row["reason"] if "reason" in row.keys() and row["reason"] else None) or meta.get("static_reason")
                if retired_only and r_code not in {"file_hook_recipe_retired", "profile_channel_retired", "legacy_recipe_retired"}:
                    continue
                row_home = messages.profile_key(notice.get("claude_home")) if notice.get("claude_home") else None
                if norm_prof is not None or session_set is not None or norm_anc:
                    matched_profile = False
                    if norm_prof is not None and row_home == norm_prof:
                        matched_profile = True
                    if session_set is not None and notice.get("session") in session_set and (row_home is None or row_home == norm_prof):
                        matched_profile = True
                    if norm_anc and row_home in norm_anc:
                        matched_profile = True
                    if not matched_profile:
                        continue
                if bool(row["notice_only"]):
                    rearmed += db.execute(
                        "UPDATE wakes SET state='notice_due', due=?, result=NULL WHERE id=? AND state='parked_static'",
                        (now, row["id"]),
                    ).rowcount
                    notice_candidates.append((row["id"], notice))
                else:
                    rearmed += db.execute(
                        "UPDATE wakes SET state='pending', due=?, result=NULL WHERE id=? AND state='parked_static'",
                        (now, row["id"]),
                    ).rowcount
    except (OSError, ValueError, sqlite3.Error):
        return 0
    if notice_candidates:
        from src.adapters import claude_file_hook
        delivered_ids = []
        for wid, notice in notice_candidates:
            if notice.get("client") == "claude":
                try:
                    out = claude_file_hook.deliver_notice_only(
                        root, wid, notice["session"], claude_home=notice.get("claude_home")
                    )
                    if out.get("ok"):
                        delivered_ids.append(wid)
                except Exception:
                    pass
        if delivered_ids:
            try:
                with closing(_open(root, timeout=timeout)) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    for wid in delivered_ids:
                        db.execute(
                            "UPDATE wakes SET state='suppressed', result=? WHERE id=? AND state='notice_due'",
                            (json.dumps({"status": "suppressed", "notice_only_delivered": True}), wid),
                        )
            except (OSError, ValueError, sqlite3.Error):
                pass
    if rearmed and trigger_worker:
        from src.runtime import wake_worker
        wake_worker.resume(root)
    return rearmed


def inspect_parked_readiness(root, identifier, *, route="local"):
    """Zero-write-lock readiness check for msg status on a local parked_static row (allow_recovery=False)."""
    path = _path(root)
    if not path.is_file():
        return False
    try:
        with closing(_ro_open(root, timeout=0.03)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wakes'").fetchone():
                return False
            row = db.execute("SELECT notice,expires,result,reason FROM wakes WHERE id=? AND route=? AND state='parked_static'",
                             (identifier, route)).fetchone()
        if not row or row["expires"] <= _now():
            return False
        meta = {}
        if row["result"]:
            try:
                meta = json.loads(row["result"])
            except ValueError:
                meta = {}
        r_code = (row["reason"] if "reason" in row.keys() and row["reason"] else None) or meta.get("static_reason")
        if r_code == "host_contract_changed" and meta.get("xdev_version") and meta["xdev_version"] != _current_xdev_version():
            return True
        notice = json.loads(row["notice"])
        is_ready, _ = _probe_target_state(root, notice, describe_only=True)
        return bool(is_ready)
    except (OSError, ValueError, RuntimeError, TimeoutError, sqlite3.Error):
        return False


def _ready(root, notice, *, item=None):
    """Can the authorized adapter attempt this exact address? Its native result proves placement."""
    client, session = notice["client"], notice["session"]
    if client == "codex":
        if item is not None and _mode(item, notice) == "queue":
            # Explicit queue delivery uses the public CLI independently of send-now registration.
            from src.adapters import codex
            return bool(codex._cli())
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
        if item is None and notice.get("id"):
            item = messages.handle(root, "wait", {"id": notice["id"], "timeout": 0}).get("message")
        channel_ok = claude.channel_eligible(item, session, profile, root=root)
        queue = channel_ok or claude.file_hook_eligible(item, session, profile, root=root)
        return claude.route_readiness(root, session, profile, allow_queue=queue, in_delivery_process=True,
                                      allow_channel=channel_ok)["state"] == "ready"  # P4 (1)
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
    clauses, values = ["state IN ('pending','notice_due')"], []
    for field, value in (("route", route), ("peer", peer), ("id", identifier)):
        if value is not None:
            clauses.append(field + "=?")
            values.append(value)
    with closing(_open(root)) as db:
        return db.execute("SELECT * FROM wakes WHERE " + " AND ".join(clauses)
                          + " AND due<=? ORDER BY due,id LIMIT ?", (*values, _now(), limit)).fetchall()


def _min_pending_or_notice_due(db, marks, allowed):
    return db.execute(f"SELECT min(due) FROM wakes WHERE state IN ('pending','notice_due') AND route IN ({marks})", allowed).fetchone()[0]


def _next_wake_due_on_db(db, allowed_routes):
    """Unified missing-column-safe due calculator across pending/notice_due, all claimed leases, and expired parked_static."""
    allowed = tuple(allowed_routes)
    if not allowed:
        return None
    cols = {c[1] for c in db.execute("PRAGMA table_info(wakes)")}
    if not cols:
        return None
    marks = ",".join("?" for _ in allowed)
    candidates = []
    d_pend = _min_pending_or_notice_due(db, marks, allowed)
    if d_pend is not None:
        candidates.append(float(d_pend))
    res_expr = "result" if "result" in cols else "NULL"
    for c_due, c_res in db.execute(f"SELECT due, {res_expr} FROM wakes WHERE state='claimed' AND route IN ({marks})", allowed).fetchall():
        if c_due is not None:
            candidates.append(_claim_expiry(c_due, c_res))
    now = _now()
    if "notice_only" in cols:
        d_exp = db.execute(
            f"SELECT min(expires) FROM wakes WHERE state='parked_static' AND COALESCE(notice_only,0)=0 "
            f"AND expires<=? AND route IN ({marks})",
            (now, *allowed),
        ).fetchone()[0]
    else:
        d_exp = db.execute(
            f"SELECT min(expires) FROM wakes WHERE state='parked_static' AND expires<=? AND route IN ({marks})",
            (now, *allowed),
        ).fetchone()[0]
    if d_exp is not None:
        candidates.append(float(d_exp))
    return min(candidates) if candidates else None


def next_due(root, *, routes=None, timeout=0.03):
    if not _path(root).is_file():
        return None
    allowed = sorted(ROUTES if routes is None else ROUTES.intersection(routes))
    if not allowed:
        return None
    with closing(_ro_open(root, timeout=timeout)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wakes'").fetchone():
            return None
        return _next_wake_due_on_db(db, allowed)


def observation(root, identifier):
    """Body-free placement only. Neither a reservation's start nor recovery time dates an arrival.

    The caller verifies sender/recipient before exposing it.
    """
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
    try:
        with closing(_ro_open(root, timeout=0.03)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wakes'").fetchone():
                return {}
            row = db.execute("SELECT result FROM wakes WHERE id=? AND state='wake_accepted'", (identifier,)).fetchone()
    except (OSError, ValueError, sqlite3.Error):
        return {}
    scope = _recovered_placement(identifier, row[0]) if row and row[0] else None
    return {"placement": scope} if scope else {}


def schedule(root, identifier, *, route):
    """Read-only, body-free retry row for one letter on this device, or None.

    None stays unknown: expired rows are deleted, and older processes did not keep them.
    The caller verifies that the asking chat wrote this letter before exposing the row.
    """
    try:
        path = _path(root)
        if not path.is_file():
            return None
        with closing(_ro_open(root, timeout=0.03)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wakes'").fetchone():
                return None
            cols = {c[1] for c in db.execute("PRAGMA table_info(wakes)")}
            sel = ("SELECT state,due,expires,result,reason,notice_only FROM wakes WHERE id=? AND route=?"
                   if {"reason", "notice_only"} <= cols else
                   "SELECT state,due,expires,result,NULL,0 FROM wakes WHERE id=? AND route=?")
            row = db.execute(sel, (identifier, route)).fetchone()
        if row is None:
            return None
        out = {"state": row[0],
               "due_at": datetime.fromtimestamp(row[1], timezone.utc).isoformat(timespec="milliseconds"),
               "until": datetime.fromtimestamp(row[2], timezone.utc).isoformat(timespec="milliseconds")}
        if row[0] in ("parked_static", "notice_due"):
            out["static"] = True
            out["parked"] = True
            out["notice_only"] = bool(row[5])
            reason = row[4]
            if not reason and row[3]:
                try:
                    reason = json.loads(row[3]).get("static_reason")
                except ValueError:
                    reason = None
            if isinstance(reason, str) and reason in STATIC_REASONS:
                out["static_reason"] = reason
                out["reason"] = reason
        return out
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
        # A failed diagnostic lookup must not invalidate the existing mailbox receipt.
        return {"state": "unverified"}


def _busy(error):
    return getattr(error, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _defer_before_notify(root, row, *, claimed, token=None, claim_due=None):
    """The live worker observed a lock before calling the host for this letter."""
    now = _now()
    state = "expired" if now >= row["expires"] else "pending"
    delay = min(300, 5 * 2 ** min(row["probes"], 6))
    with closing(_open(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if claimed and claim_due is not None:
            changed = db.execute(
                "UPDATE wakes SET state=?,due=?,probes=probes+1,result=NULL "
                "WHERE id=? AND state='claimed' AND due=? AND probes=?",
                (state, min(row["expires"], now + delay), row["id"], claim_due, row["probes"]),
            ).rowcount
        else:
            changed = db.execute(
                "UPDATE wakes SET state=?,due=?,probes=probes+1,result=NULL "
                "WHERE id=? AND state=? AND probes=?",
                (state, min(row["expires"], now + delay), row["id"],
                 "claimed" if claimed else "pending", row["probes"]),
            ).rowcount
        if not changed:
            current = db.execute("SELECT state FROM wakes WHERE id=?", (row["id"],)).fetchone()
            state = current["state"] if current else "not_tracked"
            if not token or state not in {"suppressed", "expired"}:
                return _result(row["id"], state)
        if token:
            # Older workers ignore the new nullable column. Add it to an old
            # ledger only when a still-owned, definitely unused token needs it.
            if not any(col[1] == "unwritten_token" for col in db.execute("PRAGMA table_info(wakes)")):
                db.execute("ALTER TABLE wakes ADD COLUMN unwritten_token TEXT")
            db.execute("UPDATE wakes SET unwritten_token=? WHERE id=? AND unwritten_token IS NULL",
                       (token, row["id"]))
        if not changed:
            return _result(row["id"], state)
    return _result(row["id"], state, reason="pre_host_ledger_busy")


def _recover(root, row, allows):
    identifier, route, peer = row["id"], row["route"], row["peer"]
    notice = json.loads(row["notice"])
    now = _now()
    row_keys = row.keys()
    is_notice_only = (
        (bool(row["notice_only"]) if "notice_only" in row_keys else False)
        or (row["state"] == "notice_due")
    )
    prev_reason = row["reason"] if "reason" in row_keys else None
    if is_notice_only:
        # v1.3-C6: dedicated notice_due handler — bypasses _stored inform block and NEVER calls sessions.notify or reserve_admission.
        if row["expires"] <= now:
            with closing(_open(root)) as db, db:
                db.execute("UPDATE wakes SET state='expired' WHERE id=? AND state IN ('pending','notice_due')", (identifier,))
            return _result(identifier, "expired", notice_only=True)
        item = messages.handle(root, "wait", {"id": identifier, "timeout": 0}).get("message")
        closed = (
            not item
            or item.get("content_archived")
            or item.get("withdrawn_at")
            or item.get("read_at")
            or bool(observation(root, identifier).get("placement"))
        )
        if not closed and item.get("sender_endpoint") and item.get("recipient_identity"):
            from src.runtime import mail_contact
            closed = bool(mail_contact.related_reply(root, identifier, item["sender_endpoint"], item["recipient_identity"]))
        if closed:
            with closing(_open(root)) as db, db:
                db.execute("UPDATE wakes SET state='suppressed',result=? WHERE id=? AND state IN ('pending','notice_due')",
                           (json.dumps({"status": "suppressed", "notice_only_closed": True}), identifier))
            return _result(identifier, "suppressed", notice_only=True)
        repark_reason = None
        if notice.get("client") == "claude":
            try:
                from src.adapters import claude_file_hook
                out = claude_file_hook.deliver_notice_only(
                    root, identifier, notice["session"], claude_home=notice.get("claude_home")
                )
            except Exception:
                out = {"ok": False}
            if out.get("ok"):
                with closing(_open(root)) as db, db:
                    db.execute("UPDATE wakes SET state='suppressed',result=? WHERE id=? AND state IN ('pending','notice_due')",
                               (json.dumps({"status": "suppressed", "notice_only_delivered": True}), identifier))
                return _result(identifier, "suppressed", notice_only=True)
            repark_reason = out.get("static_reason")
        repark_reason = repark_reason or prev_reason or "static_unreachable"
        meta = json.dumps({"static": True, "parked": True, "static_reason": repark_reason,
                           "notice_only": True, "xdev_version": _current_xdev_version()},
                          sort_keys=True)
        with closing(_open(root)) as db, db:
            db.execute("UPDATE wakes SET state='parked_static',reason=?,result=? WHERE id=? AND state IN ('pending','notice_due')",
                       (repark_reason, meta, identifier))
        return _result(identifier, "parked_static", static_reason=repark_reason, notice_only=True)

    unused = row["unwritten_token"] if "unwritten_token" in row_keys else None
    if unused:
        try:
            # Compare original ID, owner token and reserved state. Never release
            # a different route's claim or downgrade an accepted/unknown result.
            _release_unwritten(root, [(identifier, unused)])
        except sqlite3.OperationalError as error:
            if not _busy(error):
                raise
            return _defer_before_notify(root, row, claimed=False)
        with closing(_open(root)) as db, db:
            db.execute("UPDATE wakes SET unwritten_token=NULL WHERE id=? AND unwritten_token=?", (identifier, unused))
    status = "expired" if row["expires"] <= now else None
    item = None
    if not status:
        item, status = _stored(root, notice, route, peer, allow_one_way=is_notice_only)
    ready = False
    probe_static = None
    if item is not None:
        # Match the side effects of the original route under its *current* policy.
        if route == "local" or (allows is not None and allows(peer, item["recipient_endpoint"])):
            try:
                ready, probe_static = _probe_target_state(root, notice, item=item, describe_only=False)
            except (OSError, ValueError, RuntimeError, TimeoutError):
                ready, probe_static = False, None
    if ready:
        # Probing can take time; re-check read/recall and the route immediately before reserving.
        item, status = _stored(root, notice, route, peer, allow_one_way=is_notice_only)
        ready = bool(item) and (route == "local" or allows(peer, item["recipient_endpoint"]))
    expired_item = None
    if status == "expired" and not is_notice_only:
        expired_item = messages.handle(root, "wait", {"id": identifier, "timeout": 0}).get("message")
    reparked = None
    with closing(_open(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if status:
            db.execute("UPDATE wakes SET state=? WHERE id=? AND state IN ('pending','notice_due')", (status, identifier))
            if status == "expired" and expired_item is not None:
                pass
            else:
                return _result(identifier, status)
        elif not ready:
            if probe_static or is_notice_only:
                repark_reason = probe_static or prev_reason or "static_unreachable"
                meta = json.dumps({"static": True, "parked": True, "static_reason": repark_reason,
                                   "notice_only": is_notice_only, "xdev_version": _current_xdev_version()},
                                  sort_keys=True)
                reparked = (repark_reason, db.execute(
                    "UPDATE wakes SET state='parked_static',reason=?,result=? WHERE id=? AND state IN ('pending','notice_due')",
                    (repark_reason, meta, identifier)).rowcount)
            else:
                delay = min(300, 5 * 2 ** min(row["probes"], 6))
                db.execute("UPDATE wakes SET due=?,probes=probes+1 WHERE id=? AND state='pending' AND probes=?",
                           (min(row["expires"], now + delay), identifier, row["probes"]))
                current = db.execute("SELECT state FROM wakes WHERE id=?", (identifier,)).fetchone()
                return _result(identifier, current["state"] if current else "expired")
        else:
            now_claim = _now()
            claim_deadline = round(now_claim + CLAIM_LEASE_SECONDS, 3)
            claim_meta = json.dumps({**_result(identifier, "claimed"), "claim_until": claim_deadline}, sort_keys=True)
            claimed = db.execute(
                "UPDATE wakes SET state='claimed', due=?, result=? "
                "WHERE id=? AND state IN ('pending','notice_due') AND probes=? AND due<=?",
                (claim_deadline, claim_meta, identifier, row["probes"], now_claim),
            ).rowcount
            if not claimed:
                return _result(identifier, "already_reserved")
    if reparked is not None:
        repark_reason, repark_count = reparked
        # B / D-4 (W3): a probe re-park after commit sends the parked receipt the host-refusal path already sends.
        if repark_count and item is not None and not is_notice_only:
            try:
                _emit_local_wake_receipt(root, item, kind_tag="parked", reason=repark_reason, origin="recovery")
            except Exception:
                pass
        return _result(identifier, "parked_static", static_reason=repark_reason, notice_only=is_notice_only)
    if status == "expired":
        if expired_item is not None:
            _emit_local_wake_receipt(root, expired_item, kind_tag="expired",
                                     reason=prev_reason or "recovery_window_ended", origin="recovery")
        return _result(identifier, "expired")

    if is_notice_only:
        # Decision 1.4: inform/invite notice_only=1 rows NEVER call sessions.notify or occupy host_admissions;
        # they only backfill an unannounced claude_file_hook_notices row and signal .pulse when a hook slot is ready.
        repark_reason = None
        if notice.get("client") == "claude":
            try:
                from src.adapters import claude_file_hook
                out = claude_file_hook.deliver_notice_only(
                    root, identifier, notice["session"], claude_home=notice.get("claude_home")
                )
            except Exception:
                out = {"ok": False}
            if out.get("ok"):
                with closing(_open(root)) as db, db:
                    db.execute("UPDATE wakes SET state='suppressed',result=? WHERE id=? AND state='claimed' AND due=?",
                               (json.dumps({"status": "suppressed", "notice_only_delivered": True}), identifier, claim_deadline))
                return _result(identifier, "suppressed", notice_only=True)
            repark_reason = out.get("static_reason")
        repark_reason = repark_reason or prev_reason or "static_unreachable"
        meta = json.dumps({"static": True, "parked": True, "static_reason": repark_reason,
                           "notice_only": True, "xdev_version": _current_xdev_version()},
                          sort_keys=True)
        with closing(_open(root)) as db, db:
            db.execute("UPDATE wakes SET state='parked_static',reason=?,result=? WHERE id=? AND state='claimed' AND due=?",
                       (repark_reason, meta, identifier, claim_deadline))
        return _result(identifier, "parked_static", static_reason=repark_reason, notice_only=True)

    # A crash past this commit has an unknown outcome. No second submit or takeover is allowed.
    static_reason = None
    try:
        mode = _mode(item, notice)
        native_notice = dict(notice)
        descriptor = sessions.descriptor(notice["client"])
        if mode == "send_now" and descriptor.get("native_send_now_flag") == "steer":
            native_notice["steer"] = True
        if mode == "queue" and descriptor.get("force_queue_option"):
            native_notice["force_queue"] = True
        token = None
        try:
            token, admission = reserve_admission(root, identifier, source="recovery")
            if token:
                item, stop = _stored(root, notice, route, peer, write_fence=True)
        except sqlite3.OperationalError as error:
            if not _busy(error):
                raise
            return _defer_before_notify(root, row, claimed=True, token=token, claim_due=claim_deadline)
        if token is None and admission == "ledger_busy":
            return _defer_before_notify(root, row, claimed=True, token=None, claim_due=claim_deadline)
        if token:
            if not stop and route != "local" and not allows(peer, item["recipient_endpoint"]):
                stop = "authorization_revoked"
            if not stop and row["expires"] <= _now():
                stop = "expired"
            if stop:
                finish_admission(root, identifier, token, "not_submitted")
                with closing(_open(root)) as db, db:
                    updated_stop = db.execute("UPDATE wakes SET state=?,result=NULL WHERE id=? AND state='claimed' AND due=?",
                                              (stop, identifier, claim_deadline)).rowcount
                if updated_stop and stop == "expired" and item is not None:
                    _emit_local_wake_receipt(root, item, kind_tag="expired",
                                             reason=prev_reason or "recovery_window_ended", origin="recovery")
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
            if admission == "not_submitted":
                static_reason = static_wake_reason(native)
                if not static_reason and not _rejected(native, mode, scope):
                    # Definite non-recoverable non-write (e.g. target_mismatch / unsupported)
                    admission = "stopped_non_write"
        else:
            scope = observation(root, identifier).get("placement", "original_session") if admission == "accepted" else "unknown"
            native_status = "other_route_" + admission
        if static_reason:
            status = "parked_static"
        else:
            status = {"accepted": "wake_accepted", "not_submitted": "pending",
                      "reserved": "pending", "unknown": "wake_unconfirmed",
                      "stopped_non_write": "suppressed"}[admission]
        result = _result(identifier, status, native={"status": native_status},
                         delivery_receipt={"scope": scope, "requested_mode": mode},
                         static_reason=static_reason)
        if token and native.get("recipe_state") == "history_unavailable":
            result["recipe_state"] = "history_unavailable"
    except Exception:
        result = _result(identifier, "wake_unconfirmed")
    parked_updated = 0
    with closing(_open(root)) as db, db:
        if result["scheduled"]:
            # An exact, definite before-admission refusal can be revisited. A write or timeout cannot.
            delay = min(300, 5 * 2 ** min(row["probes"], 6))
            updated = db.execute(
                "UPDATE wakes SET state='pending',due=?,probes=probes+1,result=NULL WHERE id=? AND state='claimed' AND due=?",
                (min(row["expires"], _now() + delay), identifier, claim_deadline),
            ).rowcount
            if not updated:
                return _result(identifier, "suppressed")
        elif result["status"] == "parked_static":
            meta = json.dumps({"static": True, "parked": True, "static_reason": static_reason,
                               "notice_only": False, "xdev_version": _current_xdev_version()},
                              sort_keys=True)
            parked_updated = db.execute(
                "UPDATE wakes SET state='parked_static',reason=?,result=? WHERE id=? AND state='claimed' AND due=?",
                (static_reason, meta, identifier, claim_deadline),
            ).rowcount
        else:
            db.execute(
                "UPDATE wakes SET state=?,result=? WHERE id=? AND state='claimed' AND due=?",
                (result["status"], json.dumps(result), identifier, claim_deadline),
            )
    if parked_updated and result["status"] == "parked_static" and item is not None:
        _emit_local_wake_receipt(root, item, kind_tag="parked", reason=static_reason, origin="recovery")
    return result


def _reconcile_stale_claims(root, *, route=None, identifier=None, timeout=0.25):
    """R9C-9b: single-DB stale claimed-row reconciliation decoupled from worker_lease."""
    if not _path(root).is_file():
        return 0
    now = _now()
    clauses = ["state='claimed'"]
    params = []
    if route is not None:
        clauses.append("route=?")
        params.append(route)
    if identifier is not None:
        clauses.append("id=?")
        params.append(identifier)
    where_sql = " AND ".join(clauses)
    try:
        with closing(_ro_open(root, timeout=min(0.05, timeout), ignore_recent_busy=True)) as rdb:
            cols = {c[1] for c in rdb.execute("PRAGMA table_info(wakes)")}
            if not cols:
                return 0
            res_expr = "result" if "result" in cols else "NULL"
            cand = rdb.execute(f"SELECT due, {res_expr} FROM wakes WHERE {where_sql}", params).fetchall()
            if not any(_claim_expiry(r[0], r[1]) <= now for r in cand):
                return 0
    except sqlite3.OperationalError as err:
        if not _busy(err):
            return 0
    except (OSError, ValueError, sqlite3.Error):
        return 0

    deadline = time.monotonic() + timeout
    reconciled = 0
    try:
        with closing(_open(root, deadline=deadline)) as db, db:
            _begin_immediate_and_schema(db, deadline)
            now = _now()
            cols = {c[1] for c in db.execute("PRAGMA table_info(wakes)")}
            n_expr = "COALESCE(notice_only,0)" if "notice_only" in cols else "0"
            rows = db.execute(
                f"SELECT id, due, expires, result, {n_expr} AS n_only FROM wakes WHERE {where_sql}",
                params,
            ).fetchall()
            for row in rows:
                wid, c_due, c_exp, c_res, n_only = row["id"], row["due"], row["expires"], row["result"], row["n_only"]
                if _claim_expiry(c_due, c_res) > now:
                    continue
                if c_exp <= now:
                    reconciled += db.execute(
                        "UPDATE wakes SET state='expired', result=NULL WHERE id=? AND state='claimed' AND due=?",
                        (wid, c_due),
                    ).rowcount
                elif int(n_only) == 1:
                    reconciled += db.execute(
                        "UPDATE wakes SET state='notice_due', due=?, result=NULL WHERE id=? AND state='claimed' AND due=?",
                        (now, wid, c_due),
                    ).rowcount
                else:
                    reconciled += db.execute(
                        "UPDATE wakes SET state='pending', due=?, probes=probes+1, result=NULL WHERE id=? AND state='claimed' AND due=?",
                        (now, wid, c_due),
                    ).rowcount
    except (OSError, ValueError, sqlite3.Error):
        return 0
    return reconciled


def _prune_expired_in_tick(root, *, timeout=0.25):
    if not _path(root).is_file():
        return
    now = _now()
    try:
        with closing(_ro_open(root, timeout=min(0.05, timeout), ignore_recent_busy=True)) as rdb:
            cols = {c[1] for c in rdb.execute("PRAGMA table_info(wakes)")}
            if not cols:
                return
            if not rdb.execute("SELECT 1 FROM wakes WHERE expires<=? LIMIT 1", (now,)).fetchone():
                return
    except sqlite3.OperationalError as err:
        if not _busy(err):
            return
    except (OSError, ValueError, sqlite3.Error):
        return

    deadline = time.monotonic() + timeout
    expired_unwritten, expired_candidates = [], []
    try:
        with closing(_open(root, deadline=deadline)) as db, db:
            _begin_immediate_and_schema(db, deadline)
            expired_unwritten, expired_candidates = _prune_wakes_local_only(db, _now())
    except (OSError, ValueError, sqlite3.Error):
        return
    if expired_unwritten or expired_candidates:
        try:
            _finalize_pruned_outside_lock(root, expired_unwritten, expired_candidates)
        except Exception:
            pass


def recover(root, identifier, *, route, peer=None, allows=None):
    """Advance a previously recorded native miss for this route; no externally supplied address or mode."""
    _reconcile_stale_claims(root, route=route, identifier=identifier)
    rows = _due(root, route=route, peer=peer, identifier=identifier)
    if rows:
        return _recover(root, rows[0], allows)
    if _path(root).is_file():
        with closing(_ro_open(root, timeout=1.0)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wakes'").fetchone():
                row = db.execute("SELECT * FROM wakes WHERE id=? AND route=?", (identifier, route)).fetchone()
            else:
                row = None
        if row and (peer is None or row["peer"] == peer):
            if row["state"] == "parked_static":
                s_reason = None
                if row["result"]:
                    try:
                        s_reason = json.loads(row["result"]).get("static_reason")
                    except ValueError:
                        pass
                return _result(identifier, "parked_static", static_reason=s_reason)
            if row["result"]:
                try:
                    parsed = json.loads(row["result"])
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict) and "status" in parsed:
                    return parsed
            return _result(identifier, row["state"])
    return _result(identifier, "not_tracked")


def tick(root, *, route, peer=None, allows=None, limit=8):
    _reconcile_stale_claims(root, route=route)
    items = []
    for row in _due(root, route=route, peer=peer, limit=max(0, min(limit, 64))):
        try:
            result = _recover(root, row, allows)
        except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error):
            # Isolate bad input or unavailable local state; leave other letters runnable.
            try:
                with closing(_open(root)) as db, db:
                    db.execute("UPDATE wakes SET due=? WHERE id=? AND state IN ('pending','notice_due')",
                               (min(row["expires"], _now() + 60), row["id"]))
            except (OSError, ValueError, sqlite3.Error):
                pass
            result = _result(row["id"], "pending", reason="observation_unavailable")
        items.append(result)
    _prune_expired_in_tick(root)
    return {"processed": len(items), "items": items}
