"""Claude engine versions as data for the native pipe route (P2).

A claude-code x.y.z other than the legacy route's pinned 2.1.325 is admitted only as a candidate, and only when its
live registration shows peerProtocol 1 and its process image has the claude-code/<x.y.z>/<12hex>/claude.exe shape;
when Windows can read the image's PE file version cheaply, it must agree. Verified admissions per (profile scope,
engine version) go through the existing recipe store (recipes.record/decide: candidate, streak, promotion), so a
version is promoted by the same rule as every other learned recipe. Attempts and non-definite outcomes, which
recipes.record must not receive, are kept in a small local ledger beside it, together with the per-letter write
reservation that keeps "at most one pipe write per letter".

Nothing here reads a key, a token or a letter body.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time


PINNED_VERSION = "2.1.325"  # the legacy route's verified engine (claude.VERSION); its behaviour is unchanged
ACCEPTED_PEER_PROTOCOLS = frozenset({1})
VERSION_SHAPE = re.compile(r"\d{1,5}\.\d{1,5}\.\d{1,5}")
IMAGE_SHAPE = re.compile(r"/claude-code/(\d{1,5}\.\d{1,5}\.\d{1,5})/[0-9a-f]{12}/claude\.exe$", re.I)
RECIPE_CLIENT = "claude-pipe"
RECIPE_BASELINE = "pipe-unverified"
RECIPE_LABEL = "pipe-p1"
REFUSALS = ("peer_protocol_changed", "version_unreadable", "image_mismatch", "pe_version_mismatch", "pipe_unpublished")
LEARNED = ("verified", "candidate", "refused", "unverified")
OUTCOMES = ("registered_candidate", "written_unverified", "write_unverified", "admitted", "held_by_recipient_policy",
            "engine_held", "engine_refused", "engine_expired", "not_written", "deferred_to_hook",
            "reminded_by_hook_route", "already_written", "refused")
LEDGER_NAME = "claude-pipe-routes.sqlite3"
_DDL = (
    "CREATE TABLE IF NOT EXISTS versions (scope TEXT NOT NULL, version TEXT NOT NULL, first_seen REAL NOT NULL, "
    "last_seen REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, admissions INTEGER NOT NULL DEFAULT 0, "
    "last_outcome TEXT, last_reason TEXT, PRIMARY KEY(scope, version))",
    "CREATE TABLE IF NOT EXISTS writes (session TEXT NOT NULL, message_id TEXT NOT NULL, scope TEXT NOT NULL, "
    "version TEXT NOT NULL, home TEXT NOT NULL, notice_id TEXT NOT NULL, instance TEXT NOT NULL, "
    "status TEXT NOT NULL, claim TEXT, at REAL NOT NULL, PRIMARY KEY(session, message_id))",
)


# ---------------------------------------------------------------- structural admission of one live registration

def pe_version(image):
    """x.y.z from the image's fixed PE file-version resource, or None when it cannot be read cheaply."""
    try:
        from src.adapters import claude_profile
        raw = claude_profile._file_version(str(image))
    except Exception:
        return None
    parts = raw.split(".")[:3] if isinstance(raw, str) else []
    value = ".".join(parts)
    return value if len(parts) == 3 and VERSION_SHAPE.fullmatch(value) else None


def classify(row, image, *, pe_reader=None):
    """{"class": pinned|candidate|refused, "version", "reason"?, "pe_version"?} for a live, same-user registration."""
    version = row.get("version") if isinstance(row, dict) else None
    shown = version if isinstance(version, str) and VERSION_SHAPE.fullmatch(version) else None
    protocol = row.get("peerProtocol") if isinstance(row, dict) else None
    if type(protocol) is not int or protocol not in ACCEPTED_PEER_PROTOCOLS:
        return {"class": "refused", "reason": "peer_protocol_changed", "version": shown}
    if shown is None:
        return {"class": "refused", "reason": "version_unreadable", "version": None}
    match = IMAGE_SHAPE.search(str(image or "").replace("\\", "/"))
    if not match or match.group(1) != version:
        return {"class": "refused", "reason": "image_mismatch", "version": version}
    pe = (pe_reader or pe_version)(image)
    if pe is not None and pe != version:
        return {"class": "refused", "reason": "pe_version_mismatch", "version": version}
    return {"class": "pinned" if version == PINNED_VERSION else "candidate", "version": version,
            "pe_version": pe or "unread"}


# ---------------------------------------------------------------- profile scope of a Claude config directory

def profile_scope(root, home):
    """The file hook's scope for an enrolled profile, local-default for ~/.claude, otherwise a stable home hash."""
    try:
        resolved = Path(home).resolve()
    except (OSError, RuntimeError, ValueError):
        resolved = Path(home)
    norm = os.path.normcase(str(resolved))
    try:
        if norm == os.path.normcase(str((Path.home() / ".claude").resolve())):
            return "local-default"
    except (OSError, RuntimeError):
        pass
    try:
        from src.adapters import claude_file_hook
        db = claude_file_hook._profile_db(root, write=False)
        if db is not None:
            with closing(db):
                row = db.execute("SELECT scope FROM opted_profiles WHERE norm_home=?", (norm,)).fetchone()
            if row and isinstance(row[0], str):
                return row[0]
    except (OSError, ValueError, sqlite3.Error):
        pass
    return "home-" + hashlib.sha256(norm.encode("utf-8", "surrogatepass")).hexdigest()[:24]


def domain_scope(scope, version):
    return f"{scope}:{version}"


# ---------------------------------------------------------------- local ledger (attempts, write reservations)

def _ledger_path(root):
    path = Path(root) / "state" / LEDGER_NAME
    for item in (path.parent, path, *(path.with_name(path.name + s) for s in ("-journal", "-wal", "-shm"))):
        if item.is_symlink() or (os.name == "nt" and hasattr(item, "is_junction") and item.is_junction()):
            raise ValueError("The pipe-route ledger must belong to the local xdev state directory")
    return path


def _ledger(root, *, write):
    path = _ledger_path(root)
    if not write and not path.is_file():
        return None
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path.resolve().as_uri() + ("?mode=rwc" if write else "?mode=ro"), uri=True, timeout=2.0)
    if write:
        try:
            with db:
                for statement in _DDL:
                    db.execute(statement)
        except BaseException:
            db.close()
            raise
    return db


def note_version(root, scope, version, *, now=None):
    """Register a (scope, version) seen live; returns "new" the first time (the candidate registered in this send)."""
    now = time.time() if now is None else now
    with closing(_ledger(root, write=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        added = db.execute("INSERT OR IGNORE INTO versions(scope,version,first_seen,last_seen) VALUES (?,?,?,?)",
                           (scope, version, now, now)).rowcount
        if not added:
            db.execute("UPDATE versions SET last_seen=? WHERE scope=? AND version=?", (now, scope, version))
    return "new" if added else "known"


def note_outcome(root, scope, version, outcome, reason=None, *, attempt=True):
    if outcome not in OUTCOMES:
        raise ValueError("Unknown pipe-route outcome")
    now = time.time()
    with closing(_ledger(root, write=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR IGNORE INTO versions(scope,version,first_seen,last_seen) VALUES (?,?,?,?)",
                   (scope, version, now, now))
        db.execute("UPDATE versions SET last_seen=?, attempts=attempts+?, admissions=admissions+?, last_outcome=?, "
                   "last_reason=? WHERE scope=? AND version=?",
                   (now, 1 if attempt else 0, 1 if outcome == "admitted" else 0, outcome,
                    reason if isinstance(reason, str) and len(reason) <= 64 else None, scope, version))


def version_stats(root, scope, version):
    try:
        db = _ledger(root, write=False)
        if db is None:
            return None
        with closing(db):
            row = db.execute("SELECT first_seen,last_seen,attempts,admissions,last_outcome,last_reason FROM versions "
                             "WHERE scope=? AND version=?", (scope, version)).fetchone()
    except (OSError, ValueError, sqlite3.Error):
        return None
    if not row:
        return None
    return {"attempts": row[2], "verified_admissions": row[3], "last_outcome": row[4],
            **({"last_reason": row[5]} if row[5] else {})}


def reserve_write(root, session, message_id, *, scope, version, home, notice_id, instance, claim=None):
    """At most one pipe write per letter: True only for the first reservation of (session, letter)."""
    with closing(_ledger(root, write=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        return bool(db.execute(
            "INSERT OR IGNORE INTO writes(session,message_id,scope,version,home,notice_id,instance,status,claim,at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (session, message_id, scope, version, str(home), notice_id, instance, "reserved",
             json.dumps(claim, separators=(",", ":")) if claim else None, time.time())).rowcount)


def write_row(root, session, message_id):
    try:
        db = _ledger(root, write=False)
        if db is None:
            return None
        with closing(db):
            row = db.execute("SELECT scope,version,home,notice_id,instance,status,claim,at FROM writes "
                             "WHERE session=? AND message_id=?", (session, message_id)).fetchone()
    except (OSError, ValueError, sqlite3.Error):
        return None
    if not row:
        return None
    try:
        claim = json.loads(row[6]) if row[6] else None
    except ValueError:
        claim = None
    return {"scope": row[0], "version": row[1], "home": row[2], "notice_id": row[3], "instance": row[4],
            "status": row[5], "claim": claim, "at": row[7]}


def set_write(root, session, message_id, status, *, claim=False):
    with closing(_ledger(root, write=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if claim is False:
            db.execute("UPDATE writes SET status=? WHERE session=? AND message_id=?", (status, session, message_id))
        else:
            db.execute("UPDATE writes SET status=?, claim=? WHERE session=? AND message_id=?",
                       (status, json.dumps(claim, separators=(",", ":")) if claim else None, session, message_id))


def drop_write(root, session, message_id):
    """Only after a certain not-written outcome: nothing reached the pipe, so a later send may try once more."""
    with closing(_ledger(root, write=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM writes WHERE session=? AND message_id=? AND status IN ('reserved','not_written')",
                   (session, message_id))


# ---------------------------------------------------------------- learned state (recipe store)

def learned_state(root, scope, version, session):
    """verified (promoted), candidate (first seen or collecting evidence), refused (retired by the operator)."""
    if version == PINNED_VERSION:
        return {"learned": "verified", "basis": "pinned_version"}
    from src.adapters import recipes
    stats = version_stats(root, scope, version) or {}
    try:
        decision = recipes.decide(root, RECIPE_CLIENT, session, scope=domain_scope(scope, version),
                                  baseline=RECIPE_BASELINE, observed=RECIPE_LABEL)
    except (OSError, ValueError, sqlite3.Error):
        return {"learned": "unverified", "reason": "recipe_policy_unverified", **stats}
    if decision.get("recipe_state") == "history_unavailable":
        return {"learned": "unverified", "reason": "recipe_policy_unverified", **stats}
    state = decision.get("state")
    if state == "retired":
        return {"learned": "refused", "reason": "route_retired", **stats}
    if state == "canonical":
        return {"learned": "verified", "basis": "verified_admissions", **stats}
    return {"learned": "candidate", **stats}


def record_admission(root, scope, version, session, message_id, instance):
    """A verified admission (the notice's marker in the original transcript) is recipe evidence for this version."""
    if version == PINNED_VERSION:
        return None
    from src.adapters import recipes
    try:
        decision = recipes.record(root, RECIPE_CLIENT, session, scope=domain_scope(scope, version),
                                  baseline=RECIPE_BASELINE, observed=RECIPE_LABEL, message_id=message_id,
                                  accepted=True, instance=instance or None)
    except (OSError, ValueError, sqlite3.Error):
        return {"recipe_state": "history_unavailable"}
    return decision
