"""Bounded local retention for adapter decisions. Legacy application tables keep their original shapes."""
from contextlib import contextmanager


DAY = 86400
DOMAINS = 64
HISTORY = 3
CANDIDATES = 2
TEMPORARY = 64
EVIDENCE = 2048
RETIREMENTS = 64
HISTORY_TTL = 180 * DAY
CANDIDATE_TTL = 30 * DAY
EVIDENCE_TTL = 180 * DAY
_PHASES = {"candidate": (CANDIDATES, CANDIDATE_TTL), "superseded": (HISTORY, HISTORY_TTL)}
_NOW = "COALESCE((SELECT stamp FROM recipe_clock WHERE id=1),CAST(strftime('%s','now') AS REAL))"
_KEYS = "domain,session,letter,label,accepted"
_MATCH_OLD = "domain=OLD.domain AND session=OLD.session AND letter=OLD.letter AND label=OLD.label AND accepted=OLD.accepted"
_SCHEMA = (
    "CREATE TABLE recipe_scopes (domain INTEGER PRIMARY KEY, canonical TEXT NOT NULL, receipts INTEGER NOT NULL)",
    "CREATE TABLE recipe_clock (id INTEGER PRIMARY KEY, stamp REAL NOT NULL)",
    "CREATE TABLE recipe_plan_dates (domain INTEGER, label TEXT, stamp REAL NOT NULL, PRIMARY KEY(domain,label))",
    f"CREATE TABLE recipe_evidence_dates (domain INTEGER,session TEXT,letter TEXT,label TEXT,accepted INTEGER,stamp REAL NOT NULL,"
    f"usable INTEGER NOT NULL,PRIMARY KEY({_KEYS}))",
    "CREATE INDEX recipe_evidence_age ON recipe_evidence_dates(domain,stamp)",
    "CREATE INDEX recipe_label_proofs ON recipe_evidence_dates(domain,label,accepted,usable,stamp DESC)",
    "CREATE INDEX recipe_session_proofs ON recipe_evidence_dates(domain,label,session,accepted,usable,stamp DESC)",
    "CREATE TABLE recipe_retired (domain INTEGER,label TEXT,PRIMARY KEY(domain,label))",
    "CREATE TABLE recipe_streak_age (domain INTEGER PRIMARY KEY, stamp REAL NOT NULL)",
    """CREATE TABLE recipe_witnesses (domain INTEGER,kind TEXT,slot INTEGER,
        session TEXT,letter TEXT,label TEXT,PRIMARY KEY(domain,kind,slot))""",
    """CREATE TRIGGER recipe_primary_update AFTER UPDATE OF canonical ON domains
        WHEN NOT EXISTS(SELECT 1 FROM recipe_retired WHERE domain=NEW.id AND label=NEW.canonical) BEGIN
        UPDATE recipe_scopes SET canonical=NEW.canonical WHERE domain=NEW.id;
        DELETE FROM recipe_witnesses WHERE domain=NEW.id AND kind='primary' AND label!=NEW.canonical; END""",
    f"""CREATE TRIGGER recipe_evidence_insert AFTER INSERT ON evidence BEGIN
        INSERT OR REPLACE INTO recipe_evidence_dates VALUES (NEW.domain,NEW.session,NEW.letter,NEW.label,NEW.accepted,{_NOW},
            NEW.accepted AND NOT EXISTS(SELECT 1 FROM recipe_retired WHERE domain=NEW.domain AND label=NEW.label));
        UPDATE recipe_scopes SET receipts=receipts+1 WHERE domain=NEW.domain; END""",
    f"""CREATE TRIGGER recipe_evidence_delete AFTER DELETE ON evidence BEGIN
        DELETE FROM recipe_evidence_dates WHERE {_MATCH_OLD};
        DELETE FROM recipe_witnesses WHERE OLD.accepted=1 AND domain=OLD.domain AND label=OLD.label
            AND session=OLD.session AND letter=OLD.letter;
        DELETE FROM reactivation_receipts WHERE OLD.accepted=1 AND domain=OLD.domain AND session=OLD.session AND letter=OLD.letter;
        UPDATE recipe_scopes SET receipts=receipts-1 WHERE domain=OLD.domain; END""",
    f"""CREATE TRIGGER recipe_plan_insert AFTER INSERT ON plans BEGIN
        INSERT OR REPLACE INTO recipe_plan_dates VALUES (NEW.domain,NEW.label,{_NOW}); END""",
    f"""CREATE TRIGGER recipe_plan_delete AFTER DELETE ON plans BEGIN
        DELETE FROM recipe_plan_dates WHERE domain=OLD.domain AND label=OLD.label;
        UPDATE recipe_evidence_dates SET usable=0 WHERE domain=OLD.domain AND label=OLD.label AND usable=1
            AND OLD.label!=(SELECT canonical FROM domains WHERE id=OLD.domain)
            AND NOT EXISTS(SELECT 1 FROM exceptions x WHERE x.domain=OLD.domain AND x.label=OLD.label
                AND x.session=recipe_evidence_dates.session AND x.expires>{_NOW}
                AND recipe_evidence_dates.rowid=(SELECT ev.rowid FROM recipe_evidence_dates ev WHERE ev.domain=OLD.domain
                    AND ev.label=x.label AND ev.session=x.session AND ev.accepted=1 ORDER BY ev.stamp DESC,ev.rowid DESC LIMIT 1));
        END""",
    f"""CREATE TRIGGER recipe_streak_insert AFTER INSERT ON streaks BEGIN
        INSERT OR REPLACE INTO recipe_streak_age VALUES (NEW.domain,{_NOW});
        DELETE FROM recipe_witnesses WHERE domain=NEW.domain AND kind='streak'; END""",
    """CREATE TRIGGER recipe_streak_delete AFTER DELETE ON streaks BEGIN
        DELETE FROM recipe_streak_age WHERE domain=OLD.domain;
        DELETE FROM recipe_witnesses WHERE domain=OLD.domain AND kind='streak'; END""",
    f"""CREATE TRIGGER recipe_exception_replace BEFORE INSERT ON exceptions BEGIN
        UPDATE recipe_evidence_dates SET usable=0 WHERE domain=NEW.domain AND session=NEW.session AND usable=1
            AND label!=(SELECT canonical FROM domains WHERE id=NEW.domain)
            AND NOT EXISTS(SELECT 1 FROM plans p WHERE p.domain=NEW.domain AND p.label=recipe_evidence_dates.label)
            AND EXISTS(SELECT 1 FROM exceptions x WHERE x.domain=NEW.domain AND x.session=NEW.session
                AND x.label=recipe_evidence_dates.label AND (x.label!=NEW.label
                    OR (x.expires<={_NOW} AND recipe_evidence_dates.stamp<=x.expires)));
        END""",
    """CREATE TRIGGER recipe_exception_delete AFTER DELETE ON exceptions BEGIN
        UPDATE recipe_evidence_dates SET usable=0 WHERE domain=OLD.domain AND session=OLD.session AND label=OLD.label
            AND usable=1 AND OLD.label!=(SELECT canonical FROM domains WHERE id=OLD.domain)
            AND NOT EXISTS(SELECT 1 FROM plans WHERE domain=OLD.domain AND label=OLD.label);
        END""",
)


def exists(db, table):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


def full(db):
    return bool(db.execute("SELECT 1 FROM domains LIMIT 1 OFFSET ?", (DOMAINS - 1,)).fetchone())


@contextmanager
def writing(db, now):
    # A transaction-local clock keeps old program writers interoperable: once this
    # transaction commits, old clients' triggers use SQLite's ordinary UTC clock.
    if not exists(db, "recipe_scopes"):
        for sql in _SCHEMA:
            db.execute(sql)
    db.execute("INSERT INTO recipe_clock VALUES (1,?)", (now,))
    try:
        yield
    finally:
        db.execute("DELETE FROM recipe_clock WHERE id=1")


def scope(db, domain, canonical, now):
    if db.execute("SELECT 1 FROM recipe_scopes WHERE domain=?", (domain,)).fetchone():
        return
    # Legacy rows have no dates. Assign a grace window on the first local write
    # and use recorded insertion order to break ties, without fabricating ages.
    for phase in _PHASES:
        db.executemany("INSERT OR IGNORE INTO recipe_plan_dates VALUES (?,?,?)",
                       ((domain, name, now) for name, _ in plans(db, domain, phase, now)))
    _trim_legacy(db, domain, canonical, now)
    db.execute(f"INSERT OR IGNORE INTO recipe_evidence_dates SELECT {_KEYS},?,accepted FROM evidence "
               "WHERE domain=? ORDER BY rowid", (now, domain))
    db.execute("INSERT OR IGNORE INTO recipe_streak_age SELECT domain,? FROM streaks WHERE domain=?", (now, domain))
    db.execute("""DELETE FROM reactivation_receipts WHERE domain=? AND NOT EXISTS(
        SELECT 1 FROM evidence e WHERE e.domain=reactivation_receipts.domain AND e.session=reactivation_receipts.session
        AND e.letter=reactivation_receipts.letter AND e.label=reactivation_receipts.label AND e.accepted=1)""", (domain,))
    db.execute("INSERT INTO recipe_scopes SELECT ?,?,COUNT(*) FROM evidence WHERE domain=?", (domain, canonical, domain))


def _trim_legacy(db, domain, primary, now):
    # Do not give records already beyond the budget a second copy just to delete
    # it immediately. The source has no timestamps or explicit proof roster.
    if not db.execute("SELECT 1 FROM evidence WHERE domain=? LIMIT 1 OFFSET ?", (domain, EVIDENCE)).fetchone():
        return
    keep = set()
    labels = {primary}
    for phase in _PHASES:
        labels.update(name for name, _ in plans(db, domain, phase, now))
    for label in labels:
        keep.update(key for (key,) in db.execute(
            "SELECT rowid FROM evidence WHERE domain=? AND accepted=1 AND label=? ORDER BY rowid DESC LIMIT 3",
            (domain, label)))
    for session, label in db.execute("SELECT session,label FROM exceptions WHERE domain=? AND expires>?"
                                     " ORDER BY rowid DESC LIMIT ?", (domain, now, TEMPORARY)):
        row = db.execute("SELECT rowid FROM evidence WHERE domain=? AND accepted=1 AND label=? AND session=?"
                         " ORDER BY rowid DESC LIMIT 1", (domain, label, session)).fetchone()
        if row:
            keep.add(row[0])
    newest = db.execute("SELECT rowid FROM evidence WHERE domain=? ORDER BY rowid DESC LIMIT ?", (domain, EVIDENCE))
    for key, in newest:
        if len(keep) >= EVIDENCE:
            break
        keep.add(key)
    # Advance through the existing composite primary index in fixed-size chunks.
    # Old ledgers can be larger than RAM; only one batch and the keep set are materialized.
    lower = ()
    columns = "session,letter,label,accepted"
    while True:
        predicate = f" AND ({columns})>(?,?,?,?)" if lower else ""
        rows = db.execute(f"SELECT rowid,{columns} FROM evidence WHERE domain=?{predicate}"
                          f" ORDER BY {columns} LIMIT 256", (domain, *lower)).fetchall()
        if not rows:
            break
        db.executemany("DELETE FROM evidence WHERE rowid=?", ((row[0],) for row in rows if row[0] not in keep))
        lower = rows[-1][1:]


def blocked(db, domain, label):
    return exists(db, "recipe_retired") and bool(db.execute(
        "SELECT 1 FROM recipe_retired WHERE domain=? AND label=?", (domain, label)).fetchone())


def canonical(db, domain, value):
    if blocked(db, domain, value):
        previous = db.execute("SELECT canonical FROM recipe_scopes WHERE domain=?", (domain,)).fetchone()
        if previous:
            return previous[0]
    return value


def plans(db, domain, phase, now):
    limit, ttl = _PHASES[phase]
    if not exists(db, "recipe_plan_dates"):
        return [(name, None) for (name,) in db.execute(
            "SELECT label FROM plans WHERE domain=? AND phase=? ORDER BY rowid DESC LIMIT ?", (domain, phase, limit))]
    return db.execute("""SELECT p.label,d.stamp FROM plans p LEFT JOIN recipe_plan_dates d
        ON d.domain=p.domain AND d.label=p.label WHERE p.domain=? AND p.phase=? AND (d.stamp IS NULL OR d.stamp>?)
        AND NOT EXISTS(SELECT 1 FROM recipe_retired r WHERE r.domain=p.domain AND r.label=p.label)
        ORDER BY COALESCE(d.stamp,?) DESC,p.rowid DESC LIMIT ?""", (domain, phase, now - ttl, now, limit)).fetchall()


def usable(db, domain, session, letter, label, now):
    if not exists(db, "recipe_evidence_dates"):
        return True
    row = db.execute("SELECT stamp,usable FROM recipe_evidence_dates WHERE domain=? AND session=? AND letter=? "
                     "AND label=? AND accepted=1", (domain, session, letter, label)).fetchone()
    if row:
        return bool(row[1]) and row[0] > now - EVIDENCE_TTL
    return not db.execute("SELECT 1 FROM recipe_scopes WHERE domain=?", (domain,)).fetchone()


def clear_label(db, domain, label):
    db.execute("DELETE FROM exceptions WHERE domain=? AND label=?", (domain, label))
    db.execute("DELETE FROM plans WHERE domain=? AND label=?", (domain, label))
    db.execute("DELETE FROM streaks WHERE domain=? AND label=?", (domain, label))
    db.execute("DELETE FROM reactivation_receipts WHERE domain=? AND label=?", (domain, label))
    db.execute("UPDATE recipe_evidence_dates SET usable=0 WHERE domain=? AND label=? AND usable=1", (domain, label))


def _drop_evidence(db, domain, rows):
    db.executemany("DELETE FROM evidence WHERE domain=? AND session=? AND letter=? AND label=? AND accepted=?",
                   ((domain, *key) for key in rows))


def _protect(db, domain, canonical):
    # Keep recent proofs needed by active routes even during a flood of unrelated
    # failures. At most three per installation-wide plan and one per live override.
    protected = set(db.execute("SELECT session,letter,label,1 FROM recipe_witnesses WHERE domain=?", (domain,)))
    for (label,) in [(canonical,), *db.execute("SELECT label FROM plans WHERE domain=?", (domain,))]:
        protected.update(db.execute("""SELECT session,letter,label,accepted FROM recipe_evidence_dates
            WHERE domain=? AND label=? AND accepted=1 AND usable=1 ORDER BY stamp DESC,rowid DESC LIMIT 3""",
                                    (domain, label)))
    for session, label in db.execute("SELECT session,label FROM exceptions WHERE domain=?", (domain,)):
        row = db.execute("""SELECT session,letter,label,accepted FROM recipe_evidence_dates
            WHERE domain=? AND label=? AND session=? AND accepted=1 AND usable=1
            ORDER BY stamp DESC,rowid DESC LIMIT 1""", (domain, label, session)).fetchone()
        if row:
            protected.add(row)
    return protected


def remember(db, domain, kind, slot, session, letter, label):
    db.execute("INSERT OR REPLACE INTO recipe_witnesses VALUES (?,?,?,?,?,?)",
               (domain, kind, slot, session, letter, label))


def release(db, domain, canonical, expected, now):
    if canonical != expected:
        return {"ok": False, "status": "canonical_mismatch"}
    protected_by = []
    if db.execute("SELECT 1 FROM recipe_retired WHERE domain=? LIMIT 1", (domain,)).fetchone():
        protected_by.append("retired")
    if db.execute("SELECT 1 FROM exceptions WHERE domain=? AND expires>? LIMIT 1", (domain, now)).fetchone():
        protected_by.append("temporary")
    if protected_by:
        return {"ok": False, "status": "scope_protected", "protected_by": protected_by}
    # All tables here belong to the optional local recipe ledger. Delete legacy
    # parent rows first so their compatibility triggers still see the side tables.
    for table in ("plans", "exceptions", "streaks", "evidence", "reactivation_receipts",
                  "recipe_witnesses", "recipe_retired", "recipe_streak_age", "recipe_evidence_dates",
                  "recipe_plan_dates", "recipe_scopes"):
        db.execute(f"DELETE FROM {table} WHERE domain=?", (domain,))
    db.execute("DELETE FROM domains WHERE id=?", (domain,))
    return {"ok": True, "status": "scope_released"}


def prune(db, domain, current, now):
    # All lookups are confined to the touched domain. The receipt counter and age
    # index avoid scanning the evidence ledger on ordinary under-capacity writes.
    scope(db, domain, current, now)
    primary = canonical(db, domain, current)
    if primary != current:
        db.execute("UPDATE domains SET canonical=? WHERE id=?", (primary, domain))
        db.execute("DELETE FROM plans WHERE domain=? AND label=?", (domain, primary))
        db.execute("DELETE FROM streaks WHERE domain=?", (domain,))
    db.execute("UPDATE recipe_scopes SET canonical=? WHERE domain=? AND canonical!=?", (primary, domain, primary))
    if db.execute("SELECT 1 FROM recipe_retired WHERE domain=? LIMIT 1", (domain,)).fetchone():
        # Old binaries can still write their original tables after a downgrade.
        # Such writes never remove the operator's explicit exclusions.
        for table in ("exceptions", "streaks", "reactivation_receipts"):
            db.execute(f"DELETE FROM {table} WHERE domain=? AND label IN "
                       "(SELECT label FROM recipe_retired WHERE domain=?)", (domain, domain))
    db.execute("DELETE FROM exceptions WHERE domain=? AND expires<=?", (domain, now))
    db.execute("""DELETE FROM exceptions WHERE domain=? AND session IN (
        SELECT session FROM exceptions WHERE domain=? ORDER BY rowid DESC LIMIT -1 OFFSET ?)""",
               (domain, domain, TEMPORARY))
    for phase in _PHASES:
        keep = {label for label, _ in plans(db, domain, phase, now)}
        after = ""
        while rows := db.execute("SELECT label FROM plans WHERE domain=? AND phase=? AND label>? "
                                 "ORDER BY label LIMIT 128", (domain, phase, after)).fetchall():
            for name, in rows:
                if name not in keep:
                    # A global plan expiring must not shorten an independent chat's TTL.
                    db.execute("DELETE FROM plans WHERE domain=? AND label=?", (domain, name))
                    db.execute("DELETE FROM streaks WHERE domain=? AND label=?", (domain, name))
                    db.execute("""DELETE FROM reactivation_receipts WHERE domain=? AND label=?
                        AND NOT EXISTS(SELECT 1 FROM exceptions e WHERE e.domain=reactivation_receipts.domain
                        AND e.session=reactivation_receipts.session AND e.label=reactivation_receipts.label)""", (domain, name))
            if len(rows) < 128:
                break
            after = rows[-1][0]
    db.execute("DELETE FROM streaks WHERE domain=? AND EXISTS(SELECT 1 FROM recipe_streak_age WHERE domain=? AND stamp<=?)",
               (domain, domain, now - EVIDENCE_TTL))
    while expired := db.execute("SELECT session,letter,label,accepted FROM recipe_evidence_dates "
                                "WHERE domain=? AND stamp<=? LIMIT 256", (domain, now - EVIDENCE_TTL)).fetchall():
        _drop_evidence(db, domain, expired)
    count, = db.execute("SELECT receipts FROM recipe_scopes WHERE domain=?", (domain,)).fetchone()
    if count > EVIDENCE:
        protected = _protect(db, domain, primary)
        goal = count - EVIDENCE + min(31, EVIDENCE // 32)
        while goal > 0:
            batch = min(goal, 256)
            oldest = db.execute("""SELECT session,letter,label,accepted FROM recipe_evidence_dates
                WHERE domain=? ORDER BY stamp,rowid LIMIT ?""", (domain, batch + len(protected))).fetchall()
            victims = [key for key in oldest if key not in protected][:batch]
            if not victims:
                break
            _drop_evidence(db, domain, victims)
            goal -= len(victims)
    return primary


def settle(db, domain, now):
    # One transaction touched an already-trimmed scope at a fixed clock instant.
    # Only a new count overflow needs a second full maintenance pass.
    row = db.execute("""SELECT canonical FROM recipe_scopes WHERE domain=? AND (
        receipts>? OR EXISTS(SELECT 1 FROM plans WHERE domain=? AND phase='candidate' LIMIT 1 OFFSET ?)
        OR EXISTS(SELECT 1 FROM plans WHERE domain=? AND phase='superseded' LIMIT 1 OFFSET ?)
        OR EXISTS(SELECT 1 FROM exceptions WHERE domain=? LIMIT 1 OFFSET ?))""",
        (domain, EVIDENCE, domain, CANDIDATES, domain, HISTORY, domain, TEMPORARY)).fetchone()
    if row:
        prune(db, domain, row[0], now)


def inventory(db, row, client, scope_name, baseline, now):
    limits = {"domains": DOMAINS, "history": HISTORY, "history_days": HISTORY_TTL // DAY,
              "candidates": CANDIDATES, "candidate_days": CANDIDATE_TTL // DAY,
              "temporary": TEMPORARY, "evidence": EVIDENCE, "evidence_days": EVIDENCE_TTL // DAY,
              "reactivation": EVIDENCE, "retired": RETIREMENTS}
    counts = dict.fromkeys(("history", "candidates", "temporary", "evidence", "reactivation", "retired"), 0)
    occupied = db.execute("SELECT COUNT(*) FROM domains").fetchone()[0] if db is not None and exists(db, "domains") else 0
    capacity = {"used": occupied, "limit": DOMAINS, "full": occupied >= DOMAINS,
                "registered": bool(row)}
    if occupied >= DOMAINS and not row:
        capacity["next_action"] = "review_scopes_for_release"
    result = {"ok": True, "status": "listed", "client": client, "scope": scope_name, "canonical": baseline,
              "domain_capacity": capacity,
              "history": [], "candidates": [], "retired": [], "counts": counts, "limits": limits}
    if not row:
        return result
    domain, primary = row
    result["canonical"] = canonical(db, domain, primary)
    for phase, key in (("superseded", "history"), ("candidate", "candidates")):
        result[key] = [{"label": label, "retention_since": stamp, "expires_at": stamp + _PHASES[phase][1] if stamp is not None else None}
                       for label, stamp in plans(db, domain, phase, now) if label != result["canonical"]]
        counts[key] = len(result[key])
    if exists(db, "recipe_retired"):
        result["retired"] = [name for (name,) in db.execute("SELECT label FROM recipe_retired WHERE domain=? ORDER BY label", (domain,))]
        counts["retired"] = len(result["retired"])
    counts["temporary"] = min(TEMPORARY, db.execute("SELECT COUNT(*) FROM exceptions WHERE domain=? AND expires>?", (domain, now)).fetchone()[0])
    dated = exists(db, "recipe_scopes") and db.execute("SELECT 1 FROM recipe_scopes WHERE domain=?", (domain,)).fetchone()
    if dated:
        counts["evidence"] = min(EVIDENCE, db.execute("SELECT COUNT(*) FROM recipe_evidence_dates WHERE domain=? AND stamp>?",
                                                      (domain, now - EVIDENCE_TTL)).fetchone()[0])
    else:
        counts["evidence"] = min(EVIDENCE, db.execute("SELECT COUNT(*) FROM evidence WHERE domain=?", (domain,)).fetchone()[0])
    if exists(db, "reactivation_receipts"):
        table = " JOIN recipe_evidence_dates e USING(domain,session,letter,label) " if dated else " "
        clause = " AND e.accepted=1 AND e.usable=1 AND e.stamp>?" if dated else ""
        params = (domain, now - EVIDENCE_TTL) if dated else (domain,)
        counts["reactivation"] = min(EVIDENCE, db.execute("SELECT COUNT(*) FROM reactivation_receipts" + table +
                                                           "WHERE domain=?" + clause, params).fetchone()[0])
    return result
