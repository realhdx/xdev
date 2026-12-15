"""Join a public host's admission to a local original-chat action. Never send or retry."""

from contextlib import closing
from functools import wraps
import hashlib
import json
import sqlite3
import time
from uuid import uuid4

from src.adapters import caller_context, recipes
from src.runtime import messages, transport


MAX_PENDING = 4096
MAX_AGE = 7 * 86400
_SCHEMA = """CREATE TABLE IF NOT EXISTS trials (
    slot TEXT PRIMARY KEY, token TEXT NOT NULL, grants TEXT NOT NULL, scope TEXT NOT NULL,
    baseline TEXT NOT NULL, observed TEXT NOT NULL, instance TEXT NOT NULL,
    admitted INTEGER NOT NULL, consumed INTEGER NOT NULL, stamp REAL NOT NULL)"""


def _optional(fn):
    @wraps(fn)
    def run(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (KeyError, OSError, RuntimeError, ValueError, sqlite3.Error):
            # Evidence is optional. Its storage failure cannot change the result of a host write.
            return None
    return run


def _digest(value):
    wire = json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(wire.encode("ascii")).hexdigest()


def _grants(root, client):
    from src.adapters import host_catalog

    # Catch changes of grant or ambiguity between grant slots while the chat was processing.
    # Paths/argv stay on the device and are never stored in the evidence database.
    return host_catalog.sources(root, client)


def _path(root):
    path = root / "state" / "catalog-evidence.sqlite3"
    for item in (path.parent, path, *(path.with_name(path.name + s) for s in ("-journal", "-shm", "-wal"))):
        if item.is_symlink() or (getattr(item, "is_junction", lambda: False)()):
            raise ValueError("Catalog evidence needs local state")
    return path


@_optional
def begin(root, notice, *, scope, baseline, observed, instance, provider):
    """Stage before writing. A fresh attempt cannot inherit an earlier attempt's read."""
    client, session, letter = notice["client"], notice["session"], notice["message_id"]
    grants = _grants(root, client)
    instance_digest = caller_context.host_instance_digest(instance)
    if not instance_digest or provider not in grants:
        return None
    slot = _digest([client, session, letter])
    path = _path(root)
    path.parent.mkdir(exist_ok=True, parents=True)
    token, now = uuid4().hex, time.time()
    with closing(sqlite3.connect(path, timeout=0.25)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(_SCHEMA)
        db.execute("DELETE FROM trials WHERE stamp<?", (now - MAX_AGE,))
        if db.execute("SELECT count(*) FROM trials").fetchone()[0] >= MAX_PENDING:
            return None
        db.execute("INSERT OR REPLACE INTO trials VALUES (?,?,?,?,?,?,?,0,0,?)",
                   (slot, token, _digest(grants), scope, baseline, observed, _digest([instance_digest, provider]), now))
    return token


def _mark(root, client, session, letter, token=None):
    path = _path(root)
    if not path.is_file():
        return None
    slot = _digest([client, session, letter])
    with closing(sqlite3.connect(path, timeout=0.25)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT token,grants,scope,baseline,observed,instance,admitted,consumed "
                         "FROM trials WHERE slot=? AND stamp>=?", (slot, time.time() - MAX_AGE)).fetchone()
        if row is None or (token is not None and token != row[0]):
            return None
        grants = _grants(root, client)
        if row[1] != _digest(grants):
            return None
        registered, _, scope, baseline, observed, instance, admitted, consumed = row
        if token is None:
            witness = caller_context.catalog_witness()
            if not witness:
                return None
            instance_digest, provider = witness
            if provider is None and len(grants) == 1:
                provider = next(iter(grants))
            if provider not in grants or _digest([instance_digest, provider]) != instance:
                return None
            consumed = True
            db.execute("UPDATE trials SET consumed=1 WHERE slot=?", (slot,))
        else:
            admitted = True
            db.execute("UPDATE trials SET admitted=1 WHERE slot=?", (slot,))
    if not admitted or not consumed:
        return None
    # If a process stops between these two stores the next genuine observation can finish.
    # Concurrent read/reply actions are deduplicated by the recipes store itself.
    result = recipes.record(root, client, session, scope=scope, baseline=baseline, observed=observed,
                            instance=instance, message_id=letter, accepted=True)
    if result.get("recipe_state") not in {"history_capacity", "history_unavailable"}:
        with closing(sqlite3.connect(path, timeout=0.25)) as db, db:
            db.execute("DELETE FROM trials WHERE slot=? AND token=?", (slot, registered))
    return result


@_optional
def accept(root, token, notice, ack):
    """Called only by the catalog adapter after checking its public operation's ACK."""
    if not token or not isinstance(ack, dict) or ack.get("status") != "accepted":
        return None
    if any(ack.get(k) != notice[k] for k in ("protocol", "client", "session", "message_id", "notice_id")):
        return None
    allowed = {"next_turn", "original_session"} if notice["mode"] == "queue" else {"current_turn"}
    if ack.get("placement") not in allowed:
        return None
    return _mark(root, notice["client"], notice["session"], notice["message_id"], token)


def _own(root, endpoint, original):
    caller = caller_context.current()
    if caller["status"] != "ready" or caller["source"] != "xdev_session_meta":
        return False
    native = {"device": transport.node(root), "client": caller["client"], "session": caller["session"]}
    return (messages.matches_participant(endpoint, native, exact=True, root=root)
            and messages.matches_participant(original, native, exact=True, root=root))


@_optional
def read(root, result):
    """A local host tool's exact original chat read; a declared --as-session never qualifies."""
    letter = result.get("message") or {}
    reader = result.get("read_by_endpoint")
    if (result.get("ok") is not True or result.get("status") != "read" or result.get("read_scope") != "session"
            or result.get("id") != letter.get("id") or not letter.get("read_at") or letter.get("kind") == "receipt"
            or not _own(root, reader, letter.get("recipient_identity"))):
        return None
    return _mark(root, reader["client"], reader["session"], letter["id"])


@_optional
def reply(root, original_id, author, result, original_recipient):
    """Require the returned recipient inbox copy of the non-receipt reply to this very letter."""
    received = result.get("inbox_delivery", result)
    copy = received.get("message") or {}
    if (received.get("ok") is not True or received.get("status") not in {"received", "duplicate"}
            or not original_id or copy.get("reply_to") != original_id or copy.get("kind") == "receipt"
            or not copy.get("id") or copy["id"] != result.get("id")
            or not _own(root, author, original_recipient)
            or not messages.matches_participant(author, copy.get("sender_endpoint"), exact=True, root=root)):
        return None
    return _mark(root, author["client"], author["session"], original_id)
