"""P4 (4): one diagnostic row per Claude hook call, pulse-write times per letter, and a read-only view of both.

Stored in state/claude-hook-diag.sqlite3, a per-session ring of RING rows per table (older rows of the same session
are dropped on write; rows older than KEEP_SECONDS go on any write). Writers use a BUSY_SECONDS lock timeout, run
after a hook has printed (and flushed) its output, and swallow every error, so a hook never waits long or fails
because of a diagnostic. Body-free: no letter text and no paths; a working directory is kept only as P1's 16-hex
hash; a pulse key only as its first 16 hex characters.

hook_calls   session, seq, at, event, mode, pk, outcome, rc, claimed, lost, watch, cwd, error
pulse_writes session, seq, at, message_id, source, pk

event    SessionStart | FileChanged | CwdChanged | Stop | other
mode     sync (watch supply) | async (FileChanged) | backlog (--check-backlog) | wait (resident wait hook)
outcome  claimed_and_woke          the hook printed a reminder (exit 2) for rows it claimed
         nothing_to_remind         no new row for this chat (a sync watch supply is recorded with watch=1)
         claim_lost_to_other_route a row was held by another route's live claim, this hook's claim lost rows on
                                   commit, or another route announced this chat's letters in the last LOST_WINDOW s
         error                     the hook raised (error = exception class name)
source   send (msg send / ai notify) | notice_only (wake recovery / pipe hand-over) | late_reply (P4 2)

view() joins these with P1's announcement ledger (claude_hook_announcements in messages.sqlite3: route, engine
instance, announce time), so each notice shows its source, engine instance, announce time and pulse-write time.
"""
from contextlib import closing
from datetime import datetime, timezone
import json
import re
import sqlite3
import threading
import time
from pathlib import Path

DB_NAME = "claude-hook-diag.sqlite3"
RING = 200
KEEP_SECONDS = 14 * 86400
BUSY_SECONDS = 0.25
LOST_WINDOW = 60.0
OUTCOMES = ("claimed_and_woke", "nothing_to_remind", "claim_lost_to_other_route", "error")
MODES = ("sync", "async", "backlog", "wait")
SOURCES = ("send", "notice_only", "late_reply")
VIEW_LIMIT = 500
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HEX = re.compile(r"[0-9a-f]{16,64}")
_DDL = ("CREATE TABLE IF NOT EXISTS hook_calls (session TEXT NOT NULL, seq INTEGER PRIMARY KEY AUTOINCREMENT, "
        "at REAL NOT NULL, event TEXT NOT NULL, mode TEXT NOT NULL, pk TEXT, outcome TEXT NOT NULL, rc INTEGER, "
        "claimed INTEGER, lost INTEGER, watch INTEGER, cwd TEXT, error TEXT)",
        "CREATE INDEX IF NOT EXISTS hook_calls_session ON hook_calls(session, seq)",
        "CREATE TABLE IF NOT EXISTS pulse_writes (session TEXT NOT NULL, seq INTEGER PRIMARY KEY AUTOINCREMENT, "
        "at REAL NOT NULL, message_id TEXT NOT NULL, source TEXT NOT NULL, pk TEXT)",
        "CREATE INDEX IF NOT EXISTS pulse_writes_session ON pulse_writes(session, seq)")
_LOCAL = threading.local()


# ---------------------------------------------------------------- per-call signals from _collect (same thread)

def begin():
    _LOCAL.signals = {"in_flight": 0, "claimed": 0, "lost": 0}


def _signals():
    value = getattr(_LOCAL, "signals", None)
    return value if isinstance(value, dict) else {"in_flight": 0, "claimed": 0, "lost": 0}


def note_claims(claimed, in_flight):
    """_collect: rows this call claimed, and rows skipped because another route's claim was live."""
    try:
        sig = _signals()
        sig["claimed"] += int(claimed)
        sig["in_flight"] += int(in_flight)
        _LOCAL.signals = sig
    except Exception:
        pass


def note_commit(info, expected):
    """_collect's finalize: rows that were claimed but no longer held under this claim at commit."""
    try:
        sig = _signals()
        sig["lost"] += max(0, int(expected) - len(info.get("rows") or ()))
        _LOCAL.signals = sig
    except Exception:
        pass


# ---------------------------------------------------------------- writers (best effort, bounded)

def _path(root):
    return Path(root) / "state" / DB_NAME


def _open(root):
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=BUSY_SECONDS)
    for statement in _DDL:
        db.execute(statement)
    return db


def _trim(db, table, session, now):
    db.execute(f"DELETE FROM {table} WHERE session=? AND seq <= (SELECT seq FROM {table} WHERE session=? "
               "ORDER BY seq DESC LIMIT 1 OFFSET ?)", (session, session, RING))
    db.execute(f"DELETE FROM {table} WHERE at < ?", (now - KEEP_SECONDS,))


def _session(value):
    return value if isinstance(value, str) and _UUID.fullmatch(value) else None


def _pk(value):
    return value[:16] if isinstance(value, str) and _HEX.fullmatch(value) else None


def _recently_announced_elsewhere(root, session, mode, now):
    """Another route announced this chat's letters within LOST_WINDOW seconds (read-only, short timeout)."""
    mine = {"async": "file-changed", "wait": "wait-hook", "backlog": None, "sync": None}.get(mode)
    path = Path(root) / "state" / "messages.sqlite3"
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=BUSY_SECONDS)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='claude_hook_announcements'").fetchone():
            return False
        return db.execute("SELECT 1 FROM claude_hook_announcements WHERE session=? AND at>=? AND route<>?",
                          (session, now - LOST_WINDOW, mine or "")).fetchone() is not None


def outcome_of(root, session, mode, *, reminded, error, matched):
    sig = _signals()
    if error:
        return "error"
    if reminded:
        return "claimed_and_woke"
    if sig["in_flight"] or sig["lost"]:
        return "claim_lost_to_other_route"
    if matched and mode in ("async", "wait"):
        try:
            if _recently_announced_elsewhere(root, session, mode, time.time()):
                return "claim_lost_to_other_route"
        except Exception:
            pass
    return "nothing_to_remind"


def record_call(root, payload, ctx, code, *, mode, reminded, watch=False):
    """One row per hook call. Runs after the hook printed its output; never raises, never waits long."""
    try:
        from src.adapters import claude_hook_state
        session = _session(payload.get("session_id") if isinstance(payload, dict) else None)
        if session is None:
            return False
        event = payload.get("hook_event_name")
        event = event if event in claude_hook_state.EVENTS else "other"
        error = str(ctx.get("error"))[:48] if ctx.get("error") else None
        outcome = outcome_of(root, session, mode, reminded=reminded, error=error,
                             matched=bool(ctx.get("matched")) or mode == "wait")
        supply = ctx.get("watch") if watch else None
        cwd = claude_hook_state.cwd_key(supply.get("cwd")) if isinstance(supply, dict) else None
        sig = _signals()
        now = time.time()
        with closing(_open(root)) as db, db:
            db.execute("INSERT INTO hook_calls(session, at, event, mode, pk, outcome, rc, claimed, lost, watch, cwd, "
                       "error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                       (session, now, event, mode if mode in MODES else "sync", _pk(ctx.get("pk")), outcome,
                        int(code), sig["claimed"], sig["lost"] + sig["in_flight"], 1 if watch else 0, cwd, error))
            _trim(db, "hook_calls", session, now)
        return True
    except Exception:
        return False


def note_pulse(root, session, message_id, source, pulse_key=None):
    """The time a signal was written for one letter. Never raises."""
    try:
        session = _session(session)
        if session is None or not isinstance(message_id, str) or not 0 < len(message_id) <= 256:
            return False
        now = time.time()
        with closing(_open(root)) as db, db:
            db.execute("INSERT INTO pulse_writes(session, at, message_id, source, pk) VALUES (?,?,?,?,?)",
                       (session, now, message_id, source if source in SOURCES else "send", _pk(pulse_key)))
            _trim(db, "pulse_writes", session, now)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- read-only view (xdev diag claude)

def _iso(epoch):
    try:
        return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat(timespec="milliseconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def parse_since(text):
    """ISO time, or a relative '90s' / '15m' / '2h' / '1d'; None means the whole ring."""
    if text is None:
        return None
    match = re.fullmatch(r"(\d{1,6})([smhd])", text.strip())
    if match:
        return time.time() - int(match.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
    value = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()


def _ro(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0)


def view(root, session, since=None, claude_home=None):
    """Read-only: hook calls, pulse writes and announcements for one chat since a time. No letter bodies."""
    if _session(session) is None:
        raise ValueError("diag claude needs --session with a Claude chat ID (UUID)")
    start = parse_since(since) if since is not None else 0.0
    out = {"ok": True, "client": "claude", "session": session, "since": _iso(start) if start else None,
           "hook_calls": [], "notices": [], "fields": {
               "hook_calls": ["at", "event", "mode", "pk", "outcome", "rc", "claimed", "lost", "watch", "cwd", "error"],
               "notices": ["message_id", "pulse_writes[at, source, pk]", "announcements[route, instance, at]"]}}
    path = _path(root)
    pulses = {}
    if path.is_file():
        with closing(_ro(path)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "hook_calls" in tables:
                for row in db.execute("SELECT at, event, mode, pk, outcome, rc, claimed, lost, watch, cwd, error "
                                      "FROM hook_calls WHERE session=? AND at>=? ORDER BY seq LIMIT ?",
                                      (session, start, VIEW_LIMIT)):
                    item = dict(zip(("at", "event", "mode", "pk", "outcome", "rc", "claimed", "lost", "watch", "cwd",
                                     "error"), row))
                    item["at"] = _iso(item["at"])
                    item["watch"] = bool(item["watch"])
                    out["hook_calls"].append({k: v for k, v in item.items() if v is not None})
            if "pulse_writes" in tables:
                for at, mid, source, pk in db.execute("SELECT at, message_id, source, pk FROM pulse_writes "
                                                      "WHERE session=? AND at>=? ORDER BY seq LIMIT ?",
                                                      (session, start, VIEW_LIMIT)):
                    pulses.setdefault(mid, []).append({"at": _iso(at), "source": source, **({"pk": pk} if pk else {})})
    announced = {}
    mpath = Path(root) / "state" / "messages.sqlite3"
    if mpath.is_file():
        with closing(_ro(mpath)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='claude_hook_announcements'").fetchone():
                for mid, route, instance, at in db.execute(
                        "SELECT message_id, route, instance, at FROM claude_hook_announcements WHERE session=? AND at>=? "
                        "ORDER BY at LIMIT ?", (session, start, VIEW_LIMIT)):
                    announced.setdefault(mid, []).append({"route": route, "instance": instance or None, "at": _iso(at)})
    for mid in sorted(set(pulses) | set(announced), key=lambda m: min(
            [p["at"] or "" for p in pulses.get(m, [])] + [a["at"] or "" for a in announced.get(m, [])])):
        out["notices"].append({"message_id": mid, "pulse_writes": pulses.get(mid, []),
                               "announcements": [{k: v for k, v in a.items() if v is not None}
                                                 for a in announced.get(mid, [])]})
    try:
        from src.adapters import claude_file_hook, claude_hook_state
        slot = claude_file_hook.lookup_slot(root, session, claude_home, in_delivery_process=True, allow_merge=False)
        if slot.get("state") == "ready":
            listener = claude_hook_state.listener_view(root, slot)
            out["listener_state"] = listener.get("listener_state")
            supply = claude_hook_state.read_supply(root, slot["pulse_key"])
            if supply:
                out["watch_supply"] = {k: (_iso(v) if k in ("at", "cwd_resupplied_at") else v)
                                       for k, v in supply.items() if k in ("at", "event", "cwd", "session",
                                                                           "engine_version", "cwd_resupplied_at")}
        else:
            out["listener_state"] = "no_hook_registration"
    except Exception:
        out["listener_state"] = "check_unavailable"
    return out
