"""Local observations of adapter-defined, non-executable delivery recipes.

Adapters perform their existing authorization and exact-letter receipt checks.
This module knows only labels; no stored record grants access to a host.
"""

from contextlib import closing, contextmanager
from functools import wraps
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
from weakref import WeakValueDictionary
from src.adapters import recipe_history as history, recipe_recovery as recovery


_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_WRITERS = WeakValueDictionary()
_WRITERS_LOCK = threading.Lock()
_DDL = (
    """CREATE TABLE IF NOT EXISTS domains (
        id INTEGER PRIMARY KEY, client TEXT NOT NULL, scope TEXT NOT NULL,
        canonical TEXT NOT NULL, UNIQUE(client, scope))""",
    """CREATE TABLE IF NOT EXISTS plans (
        domain INTEGER NOT NULL, label TEXT NOT NULL, phase TEXT NOT NULL,
        PRIMARY KEY(domain, label))""",
    """CREATE TABLE IF NOT EXISTS exceptions (
        domain INTEGER NOT NULL, session TEXT NOT NULL, label TEXT NOT NULL, expires REAL NOT NULL,
        PRIMARY KEY(domain, session))""",
    """CREATE TABLE IF NOT EXISTS streaks (
        domain INTEGER PRIMARY KEY, label TEXT NOT NULL, successes INTEGER NOT NULL,
        first_session TEXT NOT NULL, first_instance TEXT, diverse INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS evidence (
        domain INTEGER NOT NULL, session TEXT NOT NULL, letter TEXT NOT NULL,
        label TEXT NOT NULL, accepted INTEGER NOT NULL,
        PRIMARY KEY(domain, session, letter, label, accepted))""",
    """CREATE UNIQUE INDEX IF NOT EXISTS one_admission_per_letter
        ON evidence(domain, session, letter) WHERE accepted = 1""",
    """CREATE INDEX IF NOT EXISTS admissions_by_letter ON evidence(domain, letter) WHERE accepted = 1""",
    """CREATE TABLE IF NOT EXISTS reactivation_receipts (
        domain INTEGER NOT NULL, session TEXT NOT NULL, letter TEXT NOT NULL, label TEXT NOT NULL,
        PRIMARY KEY(domain, session, letter))""",
)


def _label(value):
    if type(value) is not str or not _LABEL.fullmatch(value):
        raise ValueError("A recipe label must be a short local identifier")
    return value


def _identity(value):
    if type(value) is not str or not 1 <= len(value) <= 512 or not value.isprintable():
        raise ValueError("Use an exact session, instance or letter ID")
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _path(root):
    path = Path(root) / "state" / "adapter-recipes.sqlite3"
    for item in (path.parent, path, *(path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm"))):
        if item.is_symlink() or (os.name == "nt" and item.is_junction()):
            raise ValueError("Recipe storage must belong to the local xdev state directory")
    return path


def _view(canonical, state, *, duplicate=False, promoted=False):
    return {"canonical": canonical, "state": state, "matched": state not in ("unmatched", "retired"),
            "duplicate": duplicate, "promoted": promoted}


def _domain(db, client, scope):
    return db.execute("SELECT id,canonical FROM domains WHERE client=? AND scope=?", (client, scope)).fetchone()


def _state(db, domain, canonical, session, observed, now):
    if history.blocked(db, domain, observed):
        return "retired"
    if observed == canonical:
        return "canonical"
    entry = db.execute("""SELECT 1 FROM (SELECT session,label FROM exceptions WHERE domain=? AND expires>?
                       ORDER BY rowid DESC LIMIT ?) WHERE session=? AND label=?""",
                       (domain, now, history.TEMPORARY, session, observed)).fetchone()
    if entry:
        return "temporary"
    plan = db.execute("SELECT phase FROM plans WHERE domain=? AND label=?", (domain, observed)).fetchone()
    if plan and plan[0] in ("candidate", "superseded") and observed in {
            name for name, _ in history.plans(db, domain, plan[0], now)}:
        return plan[0]
    return "unmatched"


def _baseline(baseline, observed):
    return _view(baseline, "canonical" if observed == baseline else "unmatched")


def _optional_storage(operation):
    """Storage can fail independently of an already authenticated host delivery."""
    @wraps(operation)
    def run(*args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except (OSError, sqlite3.DatabaseError) as error:
            result = _baseline(kwargs["baseline"], kwargs["observed"])
            result["recipe_state"] = "history_unavailable"
            result["policy_storage"] = recovery.diagnostic(error)
            return result
    return run


@contextmanager
def _local_writer(path):
    # Keep same-process bursts from competing for SQLite's single writer.
    # Separate installation roots advance independently. SQLite still
    # serializes concurrent processes as part of the same transaction.
    key = os.path.normcase(os.path.abspath(path))
    with _WRITERS_LOCK:
        writer = _WRITERS.get(key)
        if writer is None:
            _WRITERS[key] = writer = threading.Lock()
    if not writer.acquire(timeout=2.0):
        raise TimeoutError("Local recipe history is busy")
    try:
        yield
    finally:
        writer.release()


def _present(path):
    try:
        path.stat()
        return True
    except FileNotFoundError:
        for suffix in ("-journal", "-wal", "-shm"):
            try:
                path.with_name(path.name + suffix).stat()
            except FileNotFoundError:
                continue
            raise recovery.Hold("unexpected_journal_set")
        return False


def _initialize(path, now):
    # Never expose an uncommitted first schema at the canonical path, even if
    # this process dies halfway through its first SQLite write. A competing
    # writer can publish first; we never replace that writer's database.
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".recipe-init-") as temp:
        staged = Path(temp) / path.name
        with closing(sqlite3.connect(staged)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for statement in _DDL:
                db.execute(statement)
            with history.writing(db, now):
                pass
        try:
            if os.name == "nt":
                os.rename(staged, path)  # Windows rename refuses an existing destination.
            else:
                os.link(staged, path)
        except FileExistsError:
            pass


@contextmanager
def _writer(path, now):
    with _local_writer(path):
        if not _present(path):
            _initialize(path, now)
        with closing(recovery.read_connection(path, allow_recovery=True)):
            pass
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=2.0)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE")
            recovery.checked_schema(db)
            for statement in _DDL:
                db.execute(statement)
            with history.writing(db, now):
                yield db


@contextmanager
def _maintained(db, domain, canonical, now):
    current = history.prune(db, domain, canonical, now)
    yield current
    history.settle(db, domain, now)


@_optional_storage
def decide(root, client, session, *, scope, baseline, observed, allow_recovery=False):
    """Read a local decision. A previously unseen observation changes no state."""
    for tag in (client, scope, baseline, observed):
        _label(tag)
    session = _identity(session)
    path = _path(root)
    # Path.exists() hides permission and I/O errors on supported Python versions.
    # Only a genuinely absent database is the ordinary first-use case.
    if not _present(path):
        return _baseline(baseline, observed)
    with closing(recovery.read_connection(path, allow_recovery=allow_recovery)) as db:
        row = _domain(db, client, scope)
        if not row:
            if history.full(db):
                return {**_baseline(baseline, observed), "recipe_state": "history_capacity"}
            return _baseline(baseline, observed)
        domain, canonical = row
        canonical = history.canonical(db, domain, canonical)
        return _view(canonical, _state(db, domain, canonical, session, observed, time.time()))


def _advance(db, domain, observed, session, letter, instance):
    streak = db.execute("SELECT label,successes,first_session,first_instance,diverse FROM streaks WHERE domain=?",
                        (domain,)).fetchone()
    if not streak or streak[0] != observed:
        db.execute("INSERT OR REPLACE INTO streaks VALUES (?,?,1,?,?,0)", (domain, observed, session, instance))
        history.remember(db, domain, "streak", 1, session, letter, observed)
        return False
    _, successes, first_session, first_instance, diverse = streak
    diverse = bool(diverse or session != first_session or
                   (instance is not None and first_instance is not None and instance != first_instance))
    successes += 1
    db.execute("UPDATE streaks SET successes=?,first_instance=?,diverse=? WHERE domain=?",
               (successes, first_instance or instance, diverse, domain))
    if successes == 2 or (successes >= 3 and diverse):
        history.remember(db, domain, "streak", min(successes, 3), session, letter, observed)
    return successes >= 3 and diverse


def _retired(db, domain, label):
    return db.execute("SELECT 1 FROM plans WHERE domain=? AND label=? AND phase='superseded'",
                      (domain, label)).fetchone() is not None


def _operator_proof(db, domain, session, letter, label, state):
    if state not in ("candidate", "temporary", "superseded"):
        return False
    if not history.usable(db, domain, session, letter, label, time.time()):
        return False
    if not _retired(db, domain, label):
        return True
    # Pre-upgrade ledgers know historical admissions but have no proof that
    # these letters used the old recipe after the current primary took over.
    present = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reactivation_receipts'").fetchone()
    return bool(present and db.execute(
        "SELECT 1 FROM reactivation_receipts WHERE domain=? AND session=? AND letter=? AND label=?",
        (domain, session, letter, label)).fetchone())


def _promote(db, domain, canonical, observed, *, proof=None, duplicate=False):
    db.execute("DELETE FROM recipe_witnesses WHERE domain=? AND kind='primary'", (domain,))
    if proof is not None:
        history.remember(db, domain, "primary", 1, *proof, observed)
    else:
        db.execute("INSERT INTO recipe_witnesses SELECT domain,'primary',slot,session,letter,label "
                   "FROM recipe_witnesses WHERE domain=? AND kind='streak' AND label=?", (domain, observed))
    db.execute("INSERT OR REPLACE INTO plans VALUES (?,?,'superseded')", (domain, canonical))
    db.execute("UPDATE domains SET canonical=? WHERE id=?", (observed, domain))
    db.execute("DELETE FROM plans WHERE domain=? AND label=?", (domain, observed))
    db.execute("DELETE FROM exceptions WHERE domain=? AND label=?", (domain, observed))
    db.execute("DELETE FROM streaks WHERE domain=?", (domain,))
    # This includes an operator applying a pre-upgrade, still-current candidate.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reactivation_receipts'").fetchone():
        db.execute("DELETE FROM reactivation_receipts WHERE domain=?", (domain,))
    return _view(observed, "canonical", promoted=True, duplicate=duplicate)


def _known_admission(db, domain, canonical, state, session, letter, observed, accepted, policy):
    known = db.execute("SELECT label FROM evidence WHERE domain=? AND session=? AND letter=? AND accepted=1",
                       (domain, session, letter)).fetchone()
    if not known:
        return None
    if known[0] != observed:
        return {**_view(canonical, state), "evidence_conflict": True}
    if accepted and policy == "permanent" and _operator_proof(db, domain, session, letter, observed, state):
        return _promote(db, domain, canonical, observed, proof=(session, letter), duplicate=True)
    return _view(canonical, state, duplicate=True)


def _replay(path, client, scope, session, letter, baseline, observed, accepted, policy):
    fallback = {**_baseline(baseline, observed), "duplicate": True}
    if not _present(path):
        return fallback
    # A cached host response can describe an admission older than the entire
    # local ledger. Only a still-valid recorded proof can apply an operator choice.
    now = time.time()
    write = accepted and policy == "permanent"
    if write:
        with _writer(path, now) as db:
            row = _domain(db, client, scope)
            if row:
                domain, primary = row
                with _maintained(db, domain, primary, now) as canonical:
                    state = _state(db, domain, canonical, session, observed, now)
                    known = _known_admission(db, domain, canonical, state, session, letter, observed, accepted, policy)
                    return known or _view(canonical, state, duplicate=True)
            if history.full(db):
                fallback["recipe_state"] = "history_capacity"
            return fallback
    with closing(recovery.read_connection(path)) as db:
        row = _domain(db, client, scope)
        if not row:
            if history.full(db):
                fallback["recipe_state"] = "history_capacity"
            return fallback
        domain, primary = row
        canonical = history.canonical(db, domain, primary)
        state = _state(db, domain, canonical, session, observed, now)
        known = _known_admission(db, domain, canonical, state, session, letter, observed, accepted, policy)
        return known or _view(canonical, state, duplicate=True)


@_optional_storage
def record(root, client, session, *, scope, baseline, observed, message_id, accepted,
           instance=None, policy="candidate", ttl_seconds=86400, replayed=False):
    """Record one definite outcome from an adapter, after its normal host checks.

    Pass accepted=True only for a receipt tied to this letter and chat. An
    indeterminate result must be left for that adapter's normal receipt check.
    A nondefault policy may come only from the trusted local operator path.
    Set replayed=True when the host returns a previously completed admission.
    """
    for tag in (client, scope, baseline, observed):
        _label(tag)
    if type(accepted) is not bool or type(replayed) is not bool or policy not in ("candidate", "temporary", "permanent"):
        raise ValueError("Invalid recipe outcome or policy")
    if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 7 * 86400:
        raise ValueError("Temporary recipe TTL must be between one second and seven days")
    session, letter = _identity(session), _identity(message_id)
    instance = None if instance is None else _identity(instance)
    path = _path(root)
    if replayed:
        return _replay(path, client, scope, session, letter, baseline, observed, accepted, policy)
    setup_needed = accepted and observed != baseline
    if not _present(path) and not setup_needed:
        return _baseline(baseline, observed)
    path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    with _writer(path, now) as db:
        row = _domain(db, client, scope)
        if row is None:
            if history.full(db):
                return {**_baseline(baseline, observed), "recipe_state": "history_capacity"}
            if not setup_needed:
                return _baseline(baseline, observed)
            db.execute("INSERT INTO domains(client,scope,canonical) VALUES (?,?,?)", (client, scope, baseline))
            row = _domain(db, client, scope)
        domain, canonical = row
        with _maintained(db, domain, canonical, now) as primary:
            return _observe(db, domain, primary, session, observed, letter, instance, accepted, policy, ttl_seconds, now)


def _observe(db, domain, canonical, session, observed, letter, instance, accepted, policy, ttl_seconds, now):
    state = _state(db, domain, canonical, session, observed, now)
    known = _known_admission(db, domain, canonical, state, session, letter, observed, accepted, policy)
    if known:
        return known
    if state == "retired":
        if accepted:
            # An independently authenticated admission can break a competitor's
            # run. A retired recipe gains no eligible proof from that receipt.
            db.execute("INSERT INTO evidence VALUES (?,?,?,?,1)", (domain, session, letter, observed))
            db.execute("DELETE FROM streaks WHERE domain=?", (domain,))
            db.execute("DELETE FROM reactivation_receipts WHERE domain=?", (domain,))
        return _view(canonical, state)
    if not accepted and state == "unmatched":
        # A failed first trial never creates a usable recipe.
        return _view(canonical, state)
    # Old group mail may reuse an ID across chats. Track each chat's exact
    # receipt, while letting only distinct original letters advance a streak.
    seen_letter = accepted and db.execute("SELECT 1 FROM evidence WHERE domain=? AND letter=? AND accepted=1 LIMIT 1",
                                          (domain, letter)).fetchone()
    inserted = db.execute("INSERT OR IGNORE INTO evidence VALUES (?,?,?,?,?)",
                          (domain, session, letter, observed, accepted)).rowcount
    if not inserted:
        return _view(canonical, state, duplicate=True)
    if not accepted:
        db.execute("DELETE FROM streaks WHERE domain=? AND label=?", (domain, observed))
        db.execute("DELETE FROM reactivation_receipts WHERE domain=? AND label=?", (domain, observed))
        if state == "temporary":
            db.execute("DELETE FROM exceptions WHERE domain=? AND session=?", (domain, session))
        elif state == "candidate":
            db.execute("DELETE FROM plans WHERE domain=? AND label=?", (domain, observed))
        return _view(canonical, _state(db, domain, canonical, session, observed, now))
    if state == "canonical":
        db.execute("DELETE FROM streaks WHERE domain=?", (domain,))
        db.execute("DELETE FROM reactivation_receipts WHERE domain=?", (domain,))
        return _view(canonical, state)
    retired = _retired(db, domain, observed)
    db.execute("DELETE FROM reactivation_receipts WHERE domain=? AND label!=?", (domain, observed))
    if retired:
        db.execute("UPDATE recipe_plan_dates SET stamp=? WHERE domain=? AND label=?", (now, domain, observed))
        db.execute("INSERT INTO reactivation_receipts VALUES (?,?,?,?)", (domain, session, letter, observed))
    if policy == "temporary":
        db.execute("DELETE FROM streaks WHERE domain=?", (domain,))
        db.execute("INSERT OR REPLACE INTO exceptions VALUES (?,?,?,?)", (domain, session, observed, now + ttl_seconds))
        return _view(canonical, "temporary")
    if state == "temporary" and policy == "candidate":
        db.execute("DELETE FROM streaks WHERE domain=?", (domain,))
        return _view(canonical, state)
    if policy == "permanent":
        return _promote(db, domain, canonical, observed, proof=(session, letter))
    if not seen_letter and _advance(db, domain, observed, session, letter, instance):
        return _promote(db, domain, canonical, observed)
    if seen_letter:
        db.execute("DELETE FROM streaks WHERE domain=? AND label!=?", (domain, observed))
    if retired:
        return _view(canonical, "superseded")
    db.execute("INSERT OR REPLACE INTO plans VALUES (?,?,'candidate')", (domain, observed))
    return _view(canonical, "candidate")


def apply_confirmed(root, client, session, identifier, *, scope, policy):
    """Apply an operator's choice to existing admission evidence without invoking a host."""
    if policy not in ("temporary", "permanent"):
        return None
    session, letter = _identity(session), _identity(identifier)
    path = _path(root)
    try:
        if not _present(path):
            return None
        now = time.time()
        with _writer(path, now) as db:
            row = _domain(db, _label(client), _label(scope))
            if not row:
                return None
            domain, primary = row
            with _maintained(db, domain, primary, now) as canonical:
                known = db.execute("SELECT label FROM evidence WHERE domain=? AND session=? AND letter=? AND accepted=1",
                                   (domain, session, letter)).fetchone()
                if not known:
                    return None
                label, = known
                state = _state(db, domain, canonical, session, label, now)
                if not _operator_proof(db, domain, session, letter, label, state):
                    return _view(canonical, state, duplicate=True)
                if policy == "permanent":
                    return _promote(db, domain, canonical, label, proof=(session, letter), duplicate=True)
                db.execute("INSERT OR REPLACE INTO exceptions VALUES (?,?,?,?)", (domain, session, label, now + 86400))
                return _view(canonical, "temporary", duplicate=True)
    except (OSError, sqlite3.DatabaseError) as error:
        # The independent admission gate still protects the letter from a second submission.
        return {"recipe_state": "history_unavailable", "promoted": False, "policy_storage": recovery.diagnostic(error)}


def manage(root, client, *, scope, action="list", label=None, baseline=None):
    """Inspect or change this installation's exact adapter scope. No host call or message action is made."""
    _label(client)
    _label(scope)
    if baseline is not None:
        _label(baseline)
    if action not in ("list", "retire", "reopen", "release"):
        raise ValueError("Unknown local recipe management action")
    if action == "list" and label is not None:
        raise ValueError("Listing a recipe scope does not take a label")
    if action != "list":
        _label(label)
    now = time.time()
    base = {"ok": False, "client": client, "scope": scope, "canonical": baseline}
    try:
        path = _path(root)
        if not _present(path):
            if action == "list":
                return history.inventory(None, None, client, scope, baseline, now)
            return {**base, "status": "canonical_protected" if action != "release" and label == baseline else "recipe_not_found"}
        if action == "list":
            with closing(recovery.read_connection(path)) as db:
                row = _domain(db, client, scope)
                return history.inventory(db, row, client, scope, baseline, now)
        with _writer(path, now) as db:
            row = _domain(db, client, scope)
            if not row:
                return {**base, "status": "canonical_protected" if action != "release" and label == baseline else "recipe_not_found"}
            domain, primary = row
            if action == "release":
                canonical = history.canonical(db, domain, primary)
                return {**base, "canonical": canonical, "label": label,
                        **history.release(db, domain, canonical, label, now)}
            with _maintained(db, domain, primary, now) as canonical:
                base.update(canonical=canonical, label=label)
                if label == canonical:
                    return {**base, "status": "canonical_protected"}
                blocked = history.blocked(db,domain,label)
                if action == "reopen":
                    if not blocked:
                        return {**base, "status": "recipe_not_found"}
                    history.clear_label(db,domain,label)
                    db.execute("DELETE FROM recipe_retired WHERE domain=? AND label=?", (domain,label))
                    return {**base, "ok": True, "status": "reopened", "changed": True}
                if blocked:
                    return {**base, "ok": True, "status": "retired", "changed": False}
                known = db.execute("SELECT 1 FROM plans WHERE domain=? AND label=? AND phase IN ('candidate','superseded')",
                                   (domain,label)).fetchone()
                if not known:
                    return {**base, "status": "recipe_not_found"}
                if db.execute("SELECT 1 FROM recipe_retired WHERE domain=? LIMIT 1 OFFSET ?",
                              (domain,history.RETIREMENTS-1)).fetchone():
                    return {**base, "status": "retirement_capacity"}
                history.clear_label(db,domain,label)
                db.execute("INSERT INTO recipe_retired VALUES (?,?)", (domain,label))
                return {**base, "ok": True, "status": "retired", "changed": True}
    except (OSError, sqlite3.DatabaseError) as error:
        reason = recovery.diagnostic(error)
        return {**base, "status": "history_unavailable", "policy_storage": reason, "next_action": recovery.HINTS[reason]}


def list_scopes(root, *, client=None, after_id=0):
    """Read a bounded page of installation-local scopes without creating a database."""
    if client is not None:
        _label(client)
    if type(after_id) is not int or not 0 <= after_id <= 2**63 - 1:
        raise ValueError("after_id must be a nonnegative SQLite row identifier")
    result = {"ok": True, "status": "listed", "scopes": [], "next_after_id": None}
    try:
        path = _path(root)
        if not _present(path):
            return result
        with closing(recovery.read_connection(path)) as db:
            query = "SELECT id,client,scope,canonical FROM domains WHERE id>?"
            params = [after_id]
            if client is not None:
                query += " AND client=?"
                params.append(client)
            rows = db.execute(query + " ORDER BY id LIMIT 65", params).fetchall()
            result["scopes"] = [{"id": key, "client": app, "scope": scope, "canonical": history.canonical(db, key, primary)}
                                for key, app, scope, primary in rows[:64]]
            if len(rows) > 64:
                result["next_after_id"] = rows[63][0]
            return result
    except (OSError, sqlite3.DatabaseError) as error:
        reason = recovery.diagnostic(error)
        return {**result, "ok": False, "status": "history_unavailable", "policy_storage": reason, "next_action": recovery.HINTS[reason]}
