"""P4 (2): a reply that arrives after the sender's --wait-reply ended wakes the waiting chat, at most once.

The wire is unchanged. A tool-result return address stays exactly {device, channel, request_id} (1.1.4 and 1.1.5
receivers reject any other key), so the fallback return endpoint {client, session, claude_home/codex_home,
delivery: "queue"} is kept on the sending device only, keyed by the request ID, in state/late-replies.sqlite3.
It is the waiting chat's own sender endpoint, which the reply already names as its recipient (messages.py
resolve_reply_route), so an older replier needs nothing new and an older sender simply has no fallback.

States: waiting -> answered (the wait got its reply) | ended (the wait ended without one; M01 below) -> delivering ->
delivered | not_submitted | unknown | failed. Only the process that moves a row from ended to delivering wakes the
chat (one UPDATE with a state check), so each exchange is woken at most once, by the reply's arrival or by the end of
the wait, whichever comes second. A wait that never ended cleanly counts as ended after its deadline plus GRACE
seconds; sweep() (run by the CLI's existing recovery entry) wakes such a row once when its reply already arrived.

review.11 (B1): delivered only when the wake route confirmed it (Claude: hook signal written or already announced;
Codex: queued or already_queued, or an earlier native admission of the same letter). not_submitted keeps the
adapter's reason (nothing reached the chat); unknown means the submission result is not known: the same letter ID
must be checked before anything is retried (the Codex adapter's own ledger refuses a second submission).

1.1.6 (M01): ending a row and looking in the mailbox for a reply that already arrived are two steps. The UPDATE that
moves a row to ended also records that this check is owed (outcome reply_check_pending, detail {checks, next}); a
completed check clears it (no unread reply: the next arrival wakes) or wakes once (_deliver_once). A check that raises
(e.g. sqlite3.OperationalError "database is locked") or is cut off therefore leaves the row pending, and sweep()
re-checks it, at most CHECK_LIMIT checks in all, RECHECK_SECONDS apart. After that the row says reply_check_gave_up
(reason reply_lookup_failed, next check_inbox), never that no reply came; an arrival still wakes it once. No new
column or state: review.10/11 ledgers open unchanged (1.1.5 had no late-reply ledger), and their code reads these rows
as plain 'ended'.

1.1.6 (M01, scan): a wake can also be lost where no marker can be written: the reply arrives while this ledger itself
is locked (on_arrival can neither claim nor mark the row), or a review.10/11 ledger holds rows that M01 left plain
'ended'. So sweep() also scans, at most once per SCAN_SECONDS (mtime of the stamp file SCAN_NAME beside the ledger),
a page of up to SCAN_ROWS rows that are 'ended' and not pending (plain, or given up), kept within KEEP_SECONDS: one
mailbox query by reply_to for unread, unrecalled replies, then the usual match and _deliver_once for each hit (at most
once as before). A wait that returned the reply records 'answered' also for an 'ended' row (e.g. when resume could not re-arm
it), so a reply the chat already got is not woken again.

1.1.6 (M01, scan window): pages go newest first, ordered by (at, rowid); the stamp file holds only the (at, rowid) of
the last row examined (no ID, address or text; an empty or unreadable stamp means the newest page), the next scan
continues below it and wraps to the newest page after the last one, so no row stays out of reach behind a full page
(SCAN_ROWS rows or SCAN_LOOKUPS unmatched replies). A row whose lookup or wake raises is passed over instead of ending
the scan (sqlite3.OperationalError, a busy store, still ends it), and a scan with no candidate row leaves the stamp
alone. The limits per scan are unchanged.

Body-free: only IDs, endpoints of the sender's own chat, times and outcome codes are stored.
"""
from contextlib import closing
from datetime import datetime, timezone
import json
import os
import sqlite3
import time
from pathlib import Path

DB_NAME = "late-replies.sqlite3"
GRACE = 15
KEEP_SECONDS = 7 * 86400
BUSY_SECONDS = 2.0
STATES = ("waiting", "answered", "ended", "delivering", "delivered", "not_submitted", "unknown", "failed")
OUTCOMES = ("hook_signal_written", "hook_already_announced", "queued_to_codex", "codex_already_admitted",
            "not_submitted", "submission_unknown", "already_read", "chat_not_ready", "client_not_supported",
            "reply_not_matched", "error", "reply_check_pending", "reply_check_gave_up")
DELIVERED = ("hook_signal_written", "hook_already_announced", "queued_to_codex", "codex_already_admitted")
FINAL = {"not_submitted": "not_submitted", "submission_unknown": "unknown"}
SWEEP_LIMIT = 8
# M01: check markers of an 'ended' row (outcome column; detail {"checks": n, "next": ..., "reason"/"error" on failure})
CHECK_PENDING = "reply_check_pending"  # whether the reply already arrived is not known yet; sweep() re-checks
CHECK_GAVE_UP = "reply_check_gave_up"  # every check failed; no more rechecks (the scan and an arrival still wake once)
CHECK_LIMIT = 4  # mailbox checks per ended wait: the first one plus at most three rechecks by sweep()
RECHECK_SECONDS = 15  # least time between two checks of the same row
MARK_BUSY_SECONDS = 0.25  # on_arrival's best-effort marker: a locked ledger is left to the scan, not waited on again
# M01 scan (see the module docstring): plain or given-up 'ended' rows whose wake was lost without a marker
SCAN_NAME = "late-replies.scan"  # beside the ledger: mtime = start of the last scan; content = optional numeric cursor
SCAN_SECONDS = 60  # least time between two scans of one state folder
SCAN_ROWS = 200  # rows looked up per scan, newest page first (one mailbox query)
SCAN_LOOKUPS = 32  # unread replies matched per scan
SCAN_BUSY_SECONDS = 0.5  # the scan's mailbox query does not hold a busy msg command up for long
_DDL = ("CREATE TABLE IF NOT EXISTS late_replies (request_id TEXT PRIMARY KEY, peer TEXT NOT NULL, "
        "fallback TEXT NOT NULL, expected_sender TEXT, created REAL NOT NULL, wait_until REAL NOT NULL, "
        "state TEXT NOT NULL, reply_id TEXT, outcome TEXT, detail TEXT, at REAL NOT NULL)")


def _path(root):
    return Path(root) / "state" / DB_NAME


def _db(root, *, create=False, timeout=BUSY_SECONDS):
    path = _path(root)
    if create:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    elif not path.is_file():
        return None
    db = sqlite3.connect(path, timeout=timeout)
    db.row_factory = sqlite3.Row
    if create:
        db.execute(_DDL)
    return db


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds") if epoch else None


def fallback_endpoint(sender_endpoint):
    """{client, session, claude_home/codex_home, delivery: queue} of the waiting chat, or None for a device sender."""
    if not isinstance(sender_endpoint, dict) or not sender_endpoint.get("client") or not sender_endpoint.get("session"):
        return None
    keep = {k: v for k, v in sender_endpoint.items() if k in ("device", "client", "session", "claude_home", "codex_home")}
    return {**keep, "delivery": "queue"}


def _public(row, *, armed=None):
    if row is None:
        return None
    fallback = json.loads(row["fallback"])
    state = row["state"]
    if state == "waiting" and row["wait_until"] < time.time():
        state = "ended"  # past its deadline plus grace the wait counts as ended (read-only view)
    out = {"request_id": row["request_id"], "state": state,
           "endpoint": {k: v for k, v in fallback.items() if k != "device"},
           "wait_until": _iso(row["wait_until"])}
    if row["outcome"]:
        out["outcome"] = row["outcome"]
    if row["reply_id"]:
        out["reply_id"] = row["reply_id"]
    if row["detail"]:
        detail = json.loads(row["detail"])
        out["route"] = detail.get("route")
        out.update({k: detail[k] for k in ("reason", "next", "checks") if detail.get(k)})
    if armed:
        if row["outcome"] == CHECK_PENDING:  # M01: the check for an arrived reply did not complete; say so
            out["note"] = ("xdev could not yet check whether the reply already arrived; the next local msg command "
                           "checks again and, if it did, reminds this chat once through its own wake route. Keep the "
                           "letter ID; do not resend.")
        elif row["outcome"] == CHECK_GAVE_UP:
            out["note"] = ("xdev could not check whether the reply already arrived and stopped its quick rechecks; a "
                           "later local msg command still looks about once a minute. To get it now, use msg wait "
                           "--reply-to <letter ID>. Either way this chat is reminded at most once. Keep the letter "
                           "ID; do not resend.")
        else:
            out["note"] = ("If the reply arrives after this wait, xdev reminds this chat once through its own wake "
                           "route (Claude: the xdev hook; Codex: its queue). Keep the letter ID; do not resend.")
    return out


def register(root, request_id, sender_endpoint, *, peer, wait_seconds, expected_sender=None):
    """Before a --wait-reply wait: arm the fallback for this exchange. Never raises; None when not applicable."""
    try:
        fallback = fallback_endpoint(sender_endpoint)
        if fallback is None or fallback["client"] not in DISPATCH:
            return None
        now = time.time()
        with closing(_db(root, create=True)) as db, db:
            db.execute("DELETE FROM late_replies WHERE at < ?", (now - KEEP_SECONDS,))
            # M01: re-arming an ended row drops its check marker (wait_ended checks again after this wait).
            db.execute("INSERT INTO late_replies VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(request_id) DO UPDATE SET "
                       "wait_until=excluded.wait_until, state='waiting', outcome=NULL, detail=NULL, at=excluded.at "
                       "WHERE late_replies.state IN ('waiting','ended')",
                       (request_id, peer, json.dumps(fallback, sort_keys=True),
                        json.dumps(expected_sender, sort_keys=True) if expected_sender else None,
                        now, now + float(wait_seconds) + GRACE, "waiting", None, None, None, now))
            row = db.execute("SELECT * FROM late_replies WHERE request_id=?", (request_id,)).fetchone()
        return _public(row)
    except Exception:
        return None


def resume(root, request_id, wait_seconds):
    """msg wait --reply-to: the chat waits again; a reply in this window is returned to it, not woken.

    M01: a pending or given-up check marker is dropped; the resumed wait reads the mailbox itself, and its
    wait_ended checks again with a fresh count."""
    try:
        now = time.time()
        with closing(_db(root)) as db, db:
            db.execute("UPDATE late_replies SET state='waiting', wait_until=?, outcome=NULL, detail=NULL, at=? "
                       "WHERE request_id=? AND state='ended'", (now + float(wait_seconds) + GRACE, now, request_id))
        return True
    except Exception:
        return False


def wait_ended(root, request_id, *, got_reply):
    """After a wait. With no reply, wake now if one arrived meanwhile; otherwise the next arrival wakes. Never raises.

    M01: the row is ended with its check marked owed in one UPDATE (also a plain 'ended' row, e.g. when resume could
    not re-arm it); if the check below fails or is cut off, sweep() re-checks it instead of the wake being lost. A wait
    that got the reply records 'answered' also for an 'ended' row (resume could not re-arm it): the chat has the reply,
    so neither a recheck nor the scan wakes it again."""
    try:
        if not _path(root).is_file():
            return None
        now = time.time()
        with closing(_db(root)) as db, db:
            if got_reply:
                moved = False
                db.execute("UPDATE late_replies SET state='answered', outcome=NULL, detail=NULL, at=? WHERE "
                           "request_id=? AND state IN ('waiting','ended')", (now, request_id))
            else:
                moved = db.execute("UPDATE late_replies SET state='ended', outcome=?, detail=?, at=? WHERE "
                                   "request_id=? AND (state='waiting' OR (state='ended' AND outcome IS NULL))",
                                   (CHECK_PENDING, _marker(1), now, request_id)).rowcount == 1
            row = db.execute("SELECT * FROM late_replies WHERE request_id=?", (request_id,)).fetchone()
        if row is None:
            return None
        if moved:
            _check(root, row)
            with closing(_db(root)) as db:
                row = db.execute("SELECT * FROM late_replies WHERE request_id=?", (request_id,)).fetchone()
        return _public(row, armed=row["state"] == "ended")
    except Exception:
        return None


def on_arrival(root, message):
    """messages._deliver, after commit: a reply to an armed exchange whose wait ended wakes the chat once.

    Cheap when unused (one file check), never raises; returns a body-free summary when it acted, else None.
    M01: if this raises before the wake was claimed, an 'ended' row without a pending check is marked
    reply_check_pending with a fresh count (best effort, waiting at most MARK_BUSY_SECONDS for the ledger), so sweep()
    looks for the reply in the mailbox instead of the wake being lost. If even that write fails (this ledger is locked),
    the row stays plain 'ended' and sweep()'s scan finds the unread reply."""
    try:
        if message.get("kind") != "reply" or not message.get("reply_to") or not _path(root).is_file():
            return None
        with closing(_db(root)) as db:
            row = db.execute("SELECT * FROM late_replies WHERE request_id=?", (message["reply_to"],)).fetchone()
        if row is None or not _matches(root, row, message):
            return None
        if row["state"] == "waiting" and time.time() <= row["wait_until"]:
            return None  # the waiting call returns it
        if row["state"] not in ("waiting", "ended"):
            return None
        return _deliver_once(root, row, message, arrival=True)
    except Exception:
        try:
            with closing(_db(root, timeout=MARK_BUSY_SECONDS)) as db, db:
                db.execute("UPDATE late_replies SET outcome=?, detail=?, at=? WHERE request_id=? AND state='ended' "
                           "AND (outcome IS NULL OR outcome=?)",
                           (CHECK_PENDING, _marker(0, reason="arrival_check_failed"), time.time(),
                            message["reply_to"], CHECK_GAVE_UP))
        except Exception:
            pass
        return None


def status(root, request_id):
    try:
        with closing(_db(root)) as db:
            return _public(db.execute("SELECT * FROM late_replies WHERE request_id=?", (request_id,)).fetchone())
    except Exception:
        return None


def for_letter(root, identifier):
    """msg status (same device): the late-reply row of an original letter, or of the reply that row delivered."""
    try:
        if not _path(root).is_file():
            return None
        with closing(_db(root)) as db:
            row = (db.execute("SELECT * FROM late_replies WHERE request_id=?", (identifier,)).fetchone()
                   or db.execute("SELECT * FROM late_replies WHERE reply_id=?", (identifier,)).fetchone())
        return _public(row)
    except Exception:
        return None


def sweep(root, *, limit=SWEEP_LIMIT):
    """I3: rows still 'waiting' past their deadline plus grace (the waiting process exited without wait_ended);
    M01: and 'ended' rows whose check for an arrived reply is still owed (reply_check_pending, last touched at least
    RECHECK_SECONDS ago).

    Each waiting row becomes 'ended' with its check owed; a claimed row (one UPDATE with a state check, stamped with
    the claim's own time, so a second sweep does not re-check it within RECHECK_SECONDS) is checked: a matching reply
    that already arrived, is unread and not recalled gets the late wake once (_deliver_once, the only place a wake is
    claimed; the adapters refuse a second admission of the same letter, so an unknown result stays unknown). A failed
    check counts towards CHECK_LIMIT and ends this pass (the mailbox is likely busy; the other rows wait for the next
    pass, uncounted). A pass without a failed check then runs the throttled scan (_scan). Called from the CLI's
    existing recovery entry; cheap when unused (one file check), never raises."""
    try:
        if not _path(root).is_file():
            return []
        now = time.time()
        with closing(_db(root)) as db:
            due = [r["request_id"] for r in db.execute(
                "SELECT request_id FROM late_replies WHERE (state='waiting' AND wait_until < ?) OR "
                "(state='ended' AND outcome=? AND at < ?) ORDER BY wait_until LIMIT ?",
                (now, CHECK_PENDING, now - RECHECK_SECONDS, int(limit))).fetchall()]
        done, busy = [], False
        for request_id in due:
            now = time.time()  # the claim's own time (an earlier row of this pass may have taken long)
            with closing(_db(root)) as db, db:
                moved = db.execute("UPDATE late_replies SET state='ended', outcome=?, detail=?, at=? WHERE "
                                   "request_id=? AND state='waiting' AND wait_until < ?",
                                   (CHECK_PENDING, _marker(1), now, request_id, now)).rowcount == 1
                row = db.execute("SELECT * FROM late_replies WHERE request_id=?", (request_id,)).fetchone()
                if (not moved and row is not None and row["state"] == "ended" and row["outcome"] == CHECK_PENDING
                        and row["at"] < now - RECHECK_SECONDS):
                    detail = _detail(row)
                    checks, failure = detail.get("checks", CHECK_LIMIT), _failure(detail)
                    if not isinstance(checks, int) or checks >= CHECK_LIMIT:
                        # the last check could not record its result (failed or cut off): give up, check no more
                        _set_marker(db, row, CHECK_GAVE_UP, _marker(checks, gave_up=True, **(
                            failure or {"reason": "reply_check_unfinished"})), now)
                    else:  # claim the recheck (compare-and-set on the marker read above)
                        moved = _set_marker(db, row, CHECK_PENDING, _marker(checks + 1, **failure), now)
                    row = db.execute("SELECT * FROM late_replies WHERE request_id=?", (request_id,)).fetchone()
            if not moved or row is None:
                continue
            woke = _check(root, row)
            done.append(woke or {"request_id": request_id, "state": "ended"})
            if woke and woke.get("outcome") in (CHECK_PENDING, CHECK_GAVE_UP):
                busy = True
                break
        return done if busy else done + _scan(root, limit=limit)
    except Exception:
        return []


def _scan_cursor(stamp):
    """A legacy empty stamp or a broken cursor restarts from the newest page."""
    try:
        import math
        with stamp.open("rb") as stream:
            raw = stream.read(129)
        if not raw or len(raw) > 128:
            return None
        at, number = json.loads(raw)
        if (type(at) in (int, float) and math.isfinite(at) and 0 < at < 1e12
                and type(number) is int and 0 < number < 2**63):
            return at, number
    except (OSError, ValueError, TypeError, OverflowError):
        pass
    return None


def _record_scan(stamp, now, position):
    """Store only the sort keys, never an address, message ID or content. Preserve the scan interval."""
    from tempfile import NamedTemporaryFile
    tmp = None
    try:
        with NamedTemporaryFile(dir=stamp.parent, prefix="late-scan-", delete=False) as f:
            tmp = f.name
            if position:
                f.write(json.dumps(position).encode("ascii"))
        os.utime(tmp, (now, now))
        os.replace(tmp, stamp)
        tmp = None
    except OSError:
        pass
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _scan(root, *, limit):
    """M01 scan, the backstop for a wake lost without a marker (module docstring). At most once per SCAN_SECONDS per
    state folder: the stamp is renewed before the mailbox is read, so a busy mailbox is tried again a minute later,
    not on every command; with no candidate row the stamp is left as it is (M01-R2-5), so a wake lost later is scanned
    at the next command. Only rows that are 'ended' and not pending (those are sweep()'s rechecks): plain (no reply
    had come, or review.10/11 lost the check) or given up, one page of SCAN_ROWS at a time, newest first, continuing
    below the cursor kept in the stamp and wrapping to the newest page after the last one. One mailbox query finds
    which of them have an unread, unrecalled reply; each hit is matched as on arrival (_arrived_reply) and woken at
    most once (_deliver_once). A row whose lookup or wake raises is passed over (M01-R2-1), so it cannot hold up the
    rows after it; sqlite3.OperationalError (a busy mailbox or ledger) ends this scan instead, and that row is the
    first one looked at next time. A wait that returned the reply left the row 'answered', a read or recalled reply is
    not unread, and woken, unknown or failed rows are not 'ended', so none of these is woken. Writes no row unless it
    wakes it; never raises."""
    try:
        now = time.time()
        stamp = _path(root).with_name(SCAN_NAME)
        try:
            last = stamp.stat().st_mtime
        except OSError:
            last = None
        if last is not None and 0 <= now - last < SCAN_SECONDS:
            return []
        cursor = _scan_cursor(stamp)
        with closing(_db(root)) as db:
            sql = ("SELECT rowid AS scan_row,* FROM late_replies WHERE state='ended' AND "
                   "(outcome IS NULL OR outcome=?) AND at >= ? ")
            order = " ORDER BY at DESC, rowid DESC LIMIT ?"
            base = (CHECK_GAVE_UP, now - KEEP_SECONDS)
            rows = (db.execute(sql + "AND (at, rowid) < (?, ?)" + order, (*base, *cursor, SCAN_ROWS)).fetchall()
                    if cursor else [])
            start = cursor if rows else None  # where this page began: None is the newest page
            if not rows:
                rows = db.execute(sql + order, (*base, SCAN_ROWS)).fetchall()
        if not rows:
            return []  # nothing owed: the stamp and any cursor stay as they are
        try:
            stamp.touch()
            os.utime(stamp, (now, now))
        except OSError:
            pass  # unthrottled rather than never: the scan is one cheap query
        from src.runtime import messages
        with messages._database(root, write=False, timeout=SCAN_BUSY_SECONDS) as db:
            unread = {r[0] for r in db.execute(
                "SELECT DISTINCT reply_to FROM messages WHERE kind='reply' AND read_at IS NULL AND "
                "withdrawn_at IS NULL AND reply_to IN (%s)" % ",".join("?" * len(rows)),
                [r["request_id"] for r in rows]).fetchall()}
        done, looked, position = [], 0, start
        for row in rows:
            if looked >= SCAN_LOOKUPS or len(done) >= int(limit):
                break  # this row and the rest come first in the next scan
            if row["request_id"] in unread:
                looked += 1
                try:
                    reply = _arrived_reply(root, row)
                    woke = _deliver_once(root, row, reply) if reply is not None else None
                except sqlite3.OperationalError:
                    break  # busy: end this scan; the cursor stays before this row
                except Exception:
                    woke = None  # M01-R2-1: pass over a row that fails; the cursor moves past it
                if woke:
                    done.append(woke)
            position = row["at"], row["scan_row"]  # examined, even when no reply matches this chat
        else:
            if len(rows) < SCAN_ROWS:
                position = None  # the last page: the next scan starts from the newest page again
        if position != cursor:
            _record_scan(stamp, now, position)
        return done
    except Exception:
        return []


# ---------------------------------------------------------------- internals

def _matches(root, row, message):
    from src.runtime import messages, transport
    if message.get("withdrawn_at") or message.get("kind") != "reply":
        return False
    if not transport.directory(root).same(message.get("from"), row["peer"]):
        return False
    fallback = json.loads(row["fallback"])
    chat = messages.normalize_participant({k: v for k, v in fallback.items() if k != "delivery"})
    if not messages.matches_participant(message.get("recipient_identity"), chat, exact=True, root=root):
        return False
    expected = json.loads(row["expected_sender"]) if row["expected_sender"] else None
    return expected is None or messages.matches_participant(message.get("sender_endpoint"), expected,
                                                            exact=True, root=root)


def _arrived_reply(root, row):
    from src.runtime import messages
    with messages._database(root, write=False) as db:
        ids = [r[0] for r in db.execute("SELECT id FROM messages WHERE reply_to=? AND kind='reply' AND read_at IS NULL "
                                        "AND withdrawn_at IS NULL ORDER BY seq", (row["request_id"],)).fetchall()]
    for identifier in ids:
        item = messages.handle(root, "wait", {"id": identifier, "timeout": 0}).get("message") or {}
        if item and _matches(root, row, item):
            return item
    return None


def _check(root, row):
    """M01: check an 'ended' row whose check this process owns (outcome reply_check_pending, detail checks = n).

    Found: wake once (_deliver_once). Not found (no unread, unrecalled matching reply yet): clear the marker; the next
    arrival wakes (on_arrival). The lookup raised: keep the row pending with the reason for sweep() to re-check, or
    after CHECK_LIMIT checks record reply_check_gave_up; never 'no reply'. Marker writes compare-and-set against the
    row as claimed, so they never touch a row another process has since woken, re-armed or re-checked."""
    try:
        reply = _arrived_reply(root, row)
    except Exception as exc:
        checks = _detail(row).get("checks", CHECK_LIMIT)
        gave_up = not isinstance(checks, int) or checks >= CHECK_LIMIT
        outcome = CHECK_GAVE_UP if gave_up else CHECK_PENDING
        failure = {"reason": "reply_lookup_failed", "error": type(exc).__name__[:64]}
        with closing(_db(root)) as db, db:
            _set_marker(db, row, outcome, _marker(checks, gave_up=gave_up, **failure), time.time())
        return {"request_id": row["request_id"], "state": "ended", "outcome": outcome, "checks": checks,
                "reason": failure["reason"]}
    if reply is not None:
        return _deliver_once(root, row, reply)
    with closing(_db(root)) as db, db:
        _set_marker(db, row, None, None, time.time())
    return None


def _marker(checks, *, gave_up=False, **failure):
    """detail of a check marker (body-free): checks made or started, what comes next, the last failure if any."""
    return json.dumps({"checks": checks, "next": "check_inbox" if gave_up else "recheck_on_next_msg", **failure},
                      sort_keys=True)


def _detail(row):
    try:
        detail = json.loads(row["detail"]) if row["detail"] else {}
    except ValueError:
        detail = None
    return detail if isinstance(detail, dict) else {}


def _failure(detail):
    return {k: detail[k] for k in ("reason", "error") if k in detail}


def _set_marker(db, row, outcome, detail, now):
    """Compare-and-set the check marker of an 'ended' row against outcome/detail as read in row; True if applied."""
    return db.execute("UPDATE late_replies SET outcome=?, detail=?, at=? WHERE request_id=? AND state='ended' AND "
                      "outcome IS ? AND detail IS ?",
                      (outcome, detail, now, row["request_id"], row["outcome"], row["detail"])).rowcount == 1


def _deliver_once(root, row, message, *, arrival=False):
    """arrival (R06 F3): called on the reply's own arrival (on_arrival), so a Claude wake is its arrival signal; a wake
    at the end of the wait or from sweep() is a re-signal of a reply that came earlier and never counts as an arrival."""
    now = time.time()
    with closing(_db(root)) as db, db:
        # M01: the claim drops any check marker; the final UPDATE below records the wake's own outcome.
        won = db.execute("UPDATE late_replies SET state='delivering', reply_id=?, outcome=NULL, detail=NULL, at=? "
                         "WHERE request_id=? AND (state='ended' OR (state='waiting' AND wait_until < ?))",
                         (message["id"], now, row["request_id"], now)).rowcount == 1
    if not won:
        return None
    fallback = json.loads(row["fallback"])
    try:
        wake = DISPATCH[fallback["client"]]
        if wake is _wake_claude:
            outcome, detail = wake(root, message, fallback, signal_kind="arrival" if arrival else "resignal")
        else:
            outcome, detail = wake(root, message, fallback)
    except Exception as exc:
        outcome, detail = "error", {"error": type(exc).__name__}
    final = "delivered" if outcome in DELIVERED else FINAL.get(outcome, "failed")
    with closing(_db(root)) as db, db:
        db.execute("UPDATE late_replies SET state=?, outcome=?, detail=?, at=? WHERE request_id=? AND state='delivering'",
                   (final, outcome, json.dumps(detail, sort_keys=True), time.time(), row["request_id"]))
    return {"request_id": row["request_id"], "state": final, "outcome": outcome, **detail}


def _wake_claude(root, message, fallback, *, signal_kind="resignal"):
    from src.adapters import claude_file_hook
    if message.get("read_at"):
        return "already_read", {"route": "none"}
    found = claude_file_hook.deliver_notice_only(root, message["id"], fallback["session"],
                                                 claude_home=fallback.get("claude_home"), pulse_source="late_reply",
                                                 signal_kind=signal_kind)
    if not found.get("ok"):
        return "chat_not_ready", {"route": "file_hook", "reason": str(found.get("static_reason") or "unmatched")[:64]}
    return ("hook_signal_written" if found.get("pulsed") else "hook_already_announced"), {"route": "file_hook"}


def _wake_codex(root, message, fallback):
    from src.adapters import sessions
    if message.get("read_at"):
        return "already_read", {"route": "none"}
    result = sessions.submit(root, message["id"], fallback["session"], client="codex",
                             codex_home=fallback.get("codex_home"), force_queue=True)
    status = str(result.get("status") or "unknown")[:64]
    if result.get("ok") is False and status in ("target_mismatch", "recalled"):
        return "chat_not_ready", {"route": "codex_queue", "reason": status}
    # B1: only a confirmed queue entry (or an earlier native admission of this letter) counts as delivered.
    if result.get("ok") is True and status in ("queued", "already_queued"):
        return "queued_to_codex", {"route": "codex_queue", "status": status}
    if result.get("ok") is True and status == "already_admitted":
        return "codex_already_admitted", {"route": "codex_queue", "status": status}
    reason = str(result.get("error_code") or result.get("diagnostic_code") or status)[:64]
    if (result.get("submitted") is False or result.get("outcome") == "not_submitted"
            or status == "requires_activation"):
        return "not_submitted", {"route": "codex_queue", "status": status, "reason": reason}
    return "submission_unknown", {"route": "codex_queue", "status": status, "reason": reason, "next": "check_same_id"}


DISPATCH = {"claude": _wake_claude, "codex": _wake_codex}
