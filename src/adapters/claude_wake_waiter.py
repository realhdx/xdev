"""Resident wait hook: a parallel real-time route for idle Claude chats (P1; installed only on request).

The engine starts it as an async asyncRewake command hook on SessionStart and after every turn (Stop). It
watches only this chat's .pulse (stat plus its 16 signal bytes) with a periodic fallback check, never holds a
database lock while sleeping, and exits 2 with the fixed-template reminder only after that reminder's claim
is committed, so a letter is reminded at most once per engine instance across all routes. A newer waiter for
the same chat supersedes it; it exits 0 when its engine or parent is gone (or neither can be identified), its
registration vanished, the profile hook is disabled or the wait hook is no longer installed.

Engine 2.1.331 note: flushPendingAsyncRewakeHooks (UCi) waits up to 30 s for pending asyncRewake hooks, and
its only call site is the headless exit path, so a live waiter can delay engine exit (not turn ends) by up to
30 s. That is why this route stays off unless enabled with --claude-wait-hook on.
"""
from contextlib import closing
import os
import secrets
import sqlite3
import stat
import time
from pathlib import Path
from uuid import UUID


POLL_SECONDS = 1.0
FALLBACK_SECONDS = 30.0
CHECK_SECONDS = 5.0
REGISTRATION_GRACE_SECONDS = 20.0
MAX_LIFE_SECONDS = 86400 - 300
COLLECT_BUDGET_SECONDS = 3.0


def _sleep(seconds):
    time.sleep(seconds)


def _signature(pulse):
    """(mtime_ns, size, first 16 bytes) of the pulse, or None when it is missing or not an ordinary file."""
    from src.adapters import claude_file_hook as hook
    try:
        fp = hook._fs_path(pulse)
        info = os.lstat(fp)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400:
            return None
        with open(fp, "rb") as handle:
            head = handle.read(16)
        return info.st_mtime_ns, info.st_size, head
    except OSError:
        return None


def _own_start():
    from src.adapters import official_channel
    found = official_channel._process(os.getpid())
    return str(found["start"]) if found and found.get("start") else None


# R06 (O2): launchers between the engine and this hook. A shell (the engine runs hook commands through one) or a
# venv/py launcher waits for this process and so can outlive the chat; it is never the anchor, the nearest ancestor
# that is not one is.
WRAPPERS = frozenset({"cmd.exe", "powershell.exe", "pwsh.exe", "bash.exe", "sh.exe", "conhost.exe", "env.exe",
                      "py.exe", "uv.exe"})
VENV_LAUNCHERS = frozenset({"python.exe", "pythonw.exe"})
ANCESTOR_HOPS = 10


def _is_wrapper(image):
    if not isinstance(image, str) or not image:
        return False
    from pathlib import PureWindowsPath
    path = PureWindowsPath(image)
    name = path.name.lower()
    # a venv's Scripts\python.exe is a launcher that runs the base interpreter as its child
    return name in WRAPPERS or (name in VENV_LAUNCHERS and path.parent.name.lower() == "scripts")


def _parent():
    """(pid, start) of this hook's nearest ancestor that is not a shell or launcher wrapper, used as the engine
    anchor when the registration is unattested; None when it cannot be identified (R06 O2: a hook started under a
    shell parent must not anchor on that shell, which can outlive the chat)."""
    from src.adapters import official_channel
    try:
        parents = official_channel._parents()
        pid = os.getpid()
        for _ in range(ANCESTOR_HOPS):
            pid = parents.get(pid)
            if not pid:
                return None
            found = official_channel._process(pid)
            if not found or not found.get("start"):
                return None
            if found.get("same_user") is False:
                return None
            if _is_wrapper(found.get("image")):
                continue
            return (pid, str(found["start"]))
    except Exception:
        return None
    return None


def _give_back(root, session, pulse_key, info, *, timeout=2.0):
    """R06: the chat's engine was found gone right after this waiter committed its claim, so no running chat can see
    the reminder: un-announce the claimed rows and remove this claim's wait-hook ledger rows (the letter stays for the
    chat's next start; nothing is recorded as a reminder). True when given back."""
    from src.adapters import claude_file_hook as hook
    rows = [r[0] for r in (info or {}).get("rows") or ()]
    if not rows:
        return True
    instance = (info or {}).get("instance") or ""
    try:
        with closing(hook._mailbox_db(root, write=True, deadline=time.monotonic() + timeout)) as db, db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            for seq in rows:
                db.execute("UPDATE claude_file_hook_notices SET announced=0, "
                           "announce_count=MAX(COALESCE(announce_count, 1) - 1, 0) "
                           "WHERE session=? AND seq=? AND slot=? AND announced=1", (session, seq, pulse_key))
                for table in ("claude_hook_announcements", "claude_hook_announcement_causes"):
                    if table in tables:
                        db.execute(f"DELETE FROM {table} WHERE session=? AND seq=? AND route='wait-hook' "
                                   "AND instance=?", (session, seq, instance))
        return True
    except (OSError, ValueError, sqlite3.Error):
        return False


def _alive(identity):
    from src.adapters import claude_hook_state
    return bool(identity) and claude_hook_state._process_alive(identity[0], identity[1])


def _take_lease(root, pulse_key, token):
    from src.adapters import claude_hook_state as hs
    return hs._write_json(hs.sidecar(root, pulse_key, ".waiter.json"),
                          {"v": 1, "token": token, "pid": os.getpid(), "start": _own_start(), "at": time.time()})


def _lease_token(root, pulse_key):
    from src.adapters import claude_hook_state as hs
    return hs._read_json(hs.sidecar(root, pulse_key, ".waiter.json")).get("token")


def _registration(root, session, norm_home):
    """('row', pid, birth) / ('none',) / ('busy',) from a read-only look at the profile store."""
    from src.adapters import claude_file_hook as hook
    try:
        db = hook._profile_db(root, write=False, timeout=0.25)
        if db is None:
            return ("none",)
        with closing(db):
            row = db.execute("SELECT pid, birth FROM registrations WHERE session=? AND norm_home=?",
                             (session, norm_home)).fetchone()
            active = hook._resolve_active_tail_in_db(db, norm_home) is not None
    except sqlite3.OperationalError:
        return ("busy",)
    except (OSError, ValueError, sqlite3.Error):
        return ("none",)
    if row is None or not active:
        return ("none",)
    return ("row", row[0], row[1])


def _has_unannounced(root, session):
    """Cheap read-only check before any write transaction: an unannounced, unread notice exists for this chat."""
    path = Path(root) / "state" / "messages.sqlite3"
    if not path.is_file():
        return False
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                              "AND name='claude_file_hook_notices'").fetchone():
                return False
            return db.execute(
                "SELECT 1 FROM claude_file_hook_notices n JOIN messages m USING(seq) WHERE n.session=? "
                "AND n.announced=0 AND m.read_at IS NULL AND m.withdrawn_at IS NULL LIMIT 1",
                (session,)).fetchone() is not None
    except sqlite3.Error:
        return True  # busy or unreadable: let the bounded collect decide


def _collect_committed(root, session, norm_home, scope, pulse_key, startup_before=None, waiting_before=None):
    """Claim and commit before anything is printed; return (reminder, finalize info) or (None, None).

    R06: startup_before is this waiter's start time when SessionStart started it; a letter that was already waiting
    then is recorded as a startup reminder (reminded_on_next_start), not as a realtime wake. waiting_before is its
    start time when a turn's Stop started it; a letter already waiting then was found because the turn ended, not
    because it arrived, and is recorded as swept up (reminded_later)."""
    from src.adapters import claude_file_hook as hook
    try:
        reminder, finalize = hook._collect(root, session, norm_home, scope, pulse_key, check_backlog=False,
                                           defer_commit=True, route="wait-hook", startup_before=startup_before,
                                           waiting_before=waiting_before,
                                           deadline=time.monotonic() + COLLECT_BUDGET_SECONDS)
        if not reminder:
            return None, None
        info = finalize(learn=False)
        if isinstance(info, dict) and info.get("ok"):
            return reminder, info
    except (OSError, ValueError, sqlite3.Error):
        pass
    return None, None


def run(root, profile, payload, *, poll=POLL_SECONDS, fallback=FALLBACK_SECONDS, max_life=MAX_LIFE_SECONDS,
        ctx=None):
    """Block until this chat has a new reminder (code 2) or the waiter must stop (code 0).

    Returns (code, reminder, post); post records learning evidence after the reminder is printed.
    """
    from src.adapters import claude_file_hook as hook, claude_hook_state as hs, official_channel
    ctx = {} if ctx is None else ctx
    if not isinstance(payload, dict) or payload.get("agent_id"):
        return 0, None, None
    if payload.get("hook_event_name") not in ("SessionStart", "Stop"):
        return 0, None, None
    session = payload.get("session_id")
    if not isinstance(session, str) or str(UUID(session)) != session:
        return 0, None, None
    raw_transcript = payload.get("transcript_path")
    if not isinstance(raw_transcript, str) or not raw_transcript:
        return 0, None, None
    transcript = Path(raw_transcript)
    if not transcript.is_absolute() or transcript.name != session + ".jsonl":
        return 0, None, None
    poll = min(5.0, max(0.05, float(poll)))
    fallback = max(poll, float(fallback))
    check_every = min(CHECK_SECONDS, max(0.5, poll * 5))
    started = time.monotonic()
    # R06: letters already waiting when this waiter started are not reminded because they arrived: SessionStart makes
    # them startup reminders, a turn's Stop (refute1 B2: e.g. a letter that came while the chat was closed and was
    # missed at its start) later reminders swept up by the turn's end. Only a letter arriving after the start counts.
    waiter_started = time.time()
    startup_before = waiter_started if payload.get("hook_event_name") == "SessionStart" else None
    waiting_before = waiter_started if payload.get("hook_event_name") == "Stop" else None
    deadline = started + max(1.0, float(max_life))

    while True:
        try:
            resolved = hook._resolve_hook_profile(root, profile, transcript, db_timeout=0.5, allow_vanished_tail=True)
            break
        except sqlite3.OperationalError:
            if time.monotonic() - started > REGISTRATION_GRACE_SECONDS:
                ctx["exit"] = "store_busy"
                return 0, None, None
            _sleep(min(poll, 0.5))
    if resolved is None:
        ctx["exit"] = "not_enrolled"
        return 0, None, None
    _, norm_home, scope = resolved
    pulse_key = hook._pulse_key(norm_home, session)
    pulse = hook._state_dir(root) / (pulse_key + ".pulse")
    ctx["pk"] = pulse_key
    token = secrets.token_hex(16)
    if not _take_lease(root, pulse_key, token):
        ctx["exit"] = "lease_unavailable"
        return 0, None, None
    hs.record_seen(root, pulse_key, payload.get("hook_event_name"), mode="wait")

    try:
        own = official_channel._own_host("claude")
    except Exception:
        own = None
    own_identity = (own.get("engine_pid"), str(own.get("engine_start"))) if own else None
    # R06 (O2): the engine this hook runs under (its own claude.exe ancestor) is an anchor even when the registration
    # is unattested (checked like the registered engine); without it, the nearest non-wrapper ancestor, never a shell
    # or interpreter that can outlive the chat.
    parent = None if own_identity else _parent()
    while True:
        # On resume this hook can start before the synchronous SessionStart has re-registered the new engine,
        # so a missing or older registration is awaited for a bounded grace period instead of ending at once.
        if _lease_token(root, pulse_key) != token:
            ctx["exit"] = "superseded"
            return 0, None, None
        registration = _registration(root, session, norm_home)
        engine = None
        if registration[0] == "row":
            engine = (registration[1], registration[2]) if registration[1] is not None and registration[2] else None
            if not (engine and own_identity and own_identity != (engine[0], str(engine[1]))):
                break
        if time.monotonic() - started > REGISTRATION_GRACE_SECONDS:
            ctx["exit"] = "other_engine" if registration[0] == "row" else "registration_missing"
            return 0, None, None
        _sleep(min(poll, 0.5))
    if engine is None and own_identity is None and parent is None:
        # R06 (refute3 O1): with neither an attested engine nor a known parent process, nothing can tell this waiter
        # that its chat has closed, so it would claim letters no running chat sees. It stops; FileChanged and the
        # chat's next start still remind the chat.
        ctx["exit"] = "no_engine_anchor"
        return 0, None, None

    def engine_gone():
        return bool((engine and hook._engine_state(engine[0], engine[1]) == "exited")
                    or (own_identity and hook._engine_state(own_identity[0], own_identity[1]) == "exited")
                    or (parent and not _alive(parent)))

    def must_stop():
        if _lease_token(root, pulse_key) != token:
            return "superseded"
        if engine_gone():
            return "engine_gone"
        current = _registration(root, session, norm_home)
        if current[0] == "none":
            return "registration_gone"
        if current[0] == "row" and engine and (current[1], current[2]) != engine:
            return "registration_gone"
        if not hs.wait_hook_installed(resolved[0]):
            return "wait_hook_removed"
        return None

    last_sig = _signature(pulse)
    last_check = last_collect = time.monotonic()
    due = True  # a letter may already be waiting from before this waiter started
    while True:
        if due:
            last_collect = time.monotonic()
            if _has_unannounced(root, session):
                # refute2 N2: the periodic engine check runs only every few seconds; a waiter whose chat has just
                # closed must not claim (and record as a reminder) a letter no running chat can see. The letter stays
                # unannounced for the chat's next start. (The sender's verdict also caps such a claim.)
                if engine_gone():
                    ctx["exit"] = "engine_gone"
                    return 0, None, None
                reminder, info = _collect_committed(root, session, norm_home, scope, pulse_key,
                                                    startup_before=startup_before, waiting_before=waiting_before)
                if reminder and engine_gone():
                    # R06: the engine check and the claim are not one step; if the engine went away meanwhile, the
                    # claim is given back instead of being recorded as a reminder no running chat saw.
                    _give_back(root, session, pulse_key, info)
                    ctx["exit"] = "engine_gone"
                    return 0, None, None
                if reminder:
                    ctx.update(matched=True, exit="mail")
                    rows, instance = info.get("rows") or [], info.get("instance")
                    return 2, reminder, (lambda: hs.learn(root, session, scope, rows, "wait-hook", instance))
        now = time.monotonic()
        if now >= deadline:
            ctx["exit"] = "max_life"
            return 0, None, None
        _sleep(poll)
        if _lease_token(root, pulse_key) != token:
            ctx["exit"] = "superseded"
            return 0, None, None
        now = time.monotonic()
        if now - last_check >= check_every:
            last_check = now
            reason = must_stop()
            if reason:
                ctx["exit"] = reason
                return 0, None, None
        sig = _signature(pulse)
        due = (sig is not None and sig != last_sig) or (now - last_collect >= fallback)
        last_sig = sig if sig is not None else last_sig
