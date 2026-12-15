"""Claude file-hook observations (P1): per-call diagnostics, watch supply, honest listener state, engine
version, the announcement ledger, honest sender wording and real-time learning evidence.

Everything here is best effort and body-free. No letter text is read, diagnostic lines carry no paths,
working directories are kept only as short hashes, and every writer swallows its own errors so a hook
never fails loudly because of an observation.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import stat
import tempfile
import time


EVENTS = ("SessionStart", "FileChanged", "CwdChanged", "Stop")
# Routes that can carry a reminder to the chat. Whether a reminder was a realtime wake is decided by its recorded
# cause (R06), never by the route alone: cwd-backlog is always a later reminder, and a wait-hook or file-changed claim
# counts only when this letter's own arrival caused it.
REALTIME_ROUTES = ("wait-hook", "file-changed", "cwd-backlog")
LEARNING_ROUTES = ("wait-hook", "file-changed")
PIPE_ROUTES = ("native-pipe", "native-pipe-admitted")  # P2: the pipe's shared claim and its verified admission
ROUTES = REALTIME_ROUTES + ("startup-backlog",) + PIPE_ROUTES
WATCH_STATES = ("watch_expected", "watch_lost_after_cd", "watch_unconfirmed")
LISTENER_STATES = ("live", "listener_unverified") + WATCH_STATES
WAIT_HOOK_STATES = ("armed", "installed", "not_installed")
HOOK_ERROR_CODES = ("CLAUDE_HOOK_SIGNAL_WRITTEN", "CLAUDE_HOOK_ENGINE_EXITED", "CLAUDE_HOOK_NOT_STARTED")
NOT_CONSUMING_SECONDS = 120
# R06: why each announcement happened, recorded by the receiver at claim time.
#   arrival     this letter's own signal caused the claim (the signal of its arrival, or its own re-signal, the last one
#               written for the chat before the claim) or its pipe note, within ARRIVAL_WINDOW_SECONDS of its arrival,
#               and no newer letter for the chat had arrived
#   startup     the chat's start or resume (startup-backlog, or the wait hook's first check after SessionStart)
#   cwd_backlog a later directory change's backlog check (CwdChanged --check-backlog)
#   swept_up    claimed by an event that another letter's signal caused (its arrival or a re-signal written for it,
#               older or newer: refute4 X1), claimed after a newer letter had arrived, by the first check of a wait hook
#               a turn's Stop started while the letter was already waiting, or later than the window
#   unrecorded  an older ledger row written before causes were recorded (never treated as an arrival)
CAUSES = ("arrival", "startup", "cwd_backlog", "swept_up", "unrecorded")
# Routes whose claim can be caused by a letter's own arrival; a backlog route's cause is fixed by the route (R06 O3).
ARRIVAL_ROUTES = ("wait-hook", "file-changed", "native-pipe")
ROUTE_CAUSES = {"startup-backlog": "startup", "cwd-backlog": "cwd_backlog"}
# Both windows reuse the recipient_not_consuming window: a hook route consumes a signal within 120 s of the letter's
# receiver-side arrival or the recipient is not consuming; a realtime reminder counts as a wake only if the chat read
# the letter within 120 s of it (still unread after that, or read later: unconfirmed with both times).
ARRIVAL_WINDOW_SECONDS = NOT_CONSUMING_SECONDS
TAKE_UP_SECONDS = NOT_CONSUMING_SECONDS
CLOCK_SLACK_SECONDS = 2.0
ANNOUNCEMENTS_MAX = 8
LEDGER_KEEP_SECONDS = 30 * 86400
SIDECAR_MAX = 4096
SETTINGS_MAX = 1_048_576
TRANSCRIPT_TAIL = 262_144
CWD_SLACK_SECONDS = 1.0
# .touch.json (R06 F2): the last time a hook touched the pulse without writing a letter's signal (SessionStart,
# registration), written before the touch, so a FileChanged claim can tell that touch from a letter's signal.
SIDECARS = (".supply.json", ".seen.json", ".waiter.json", ".touch.json")
_EXECPATH_VERSION = re.compile(r"[\\/]claude-code[\\/](\d{1,5}\.\d{1,5}\.\d{1,5})(?:[\\/]|$)", re.I)
_HEX64 = re.compile(r"[0-9a-f]{64}")
LEDGER_DDL = ("CREATE TABLE IF NOT EXISTS claude_hook_announcements ("
              "session TEXT NOT NULL, seq INTEGER NOT NULL, message_id TEXT NOT NULL, route TEXT NOT NULL, "
              "instance TEXT NOT NULL DEFAULT '', at REAL NOT NULL, PRIMARY KEY(session, seq, route, instance))")
# R06: the cause of each ledger row, in a side table so an older xdev that writes the six-column ledger keeps working
# (its rows simply have no cause and are judged conservatively).
CAUSE_DDL = ("CREATE TABLE IF NOT EXISTS claude_hook_announcement_causes ("
             "session TEXT NOT NULL, seq INTEGER NOT NULL, route TEXT NOT NULL, instance TEXT NOT NULL DEFAULT '', "
             "cause TEXT NOT NULL, arrived_at REAL, at REAL NOT NULL, PRIMARY KEY(session, seq, route, instance))")
# R06 (refute4 X1): the letter whose signal was written last for a chat (one row per chat), recorded by every signal
# writer in the transaction that records the letter's notice row, before the pulse is written.
# R06 (F3): kind says whether that signal was the letter's own arrival signal (the send that delivered it, the pipe giving
# its claim back during that send, a late reply's wake on its arrival) or a later re-signal (wake recovery, a late
# reply's wake after the wait ended, a later pipe give-back). Only an arrival signal can make a claim an arrival; a row
# without a kind (written before kinds were recorded) is treated as a re-signal (under-claim). Rows older than the
# ledger retention, or naming a letter no longer in the mailbox, are pruned by every writer.
SIGNAL_DDL = ("CREATE TABLE IF NOT EXISTS claude_hook_signals ("
              "session TEXT NOT NULL PRIMARY KEY, seq INTEGER NOT NULL, at REAL NOT NULL, kind TEXT)")
SIGNAL_KINDS = ("arrival", "resignal")

SIGNAL_NEXT = {
    "watch_expected": "Check the original letter for an original-chat read or linked reply.",
    "watch_lost_after_cd": (
        "The addressed chat changed its working directory after its file watch was set up, and no newer watch "
        "supply was seen, so its engine is probably not watching the signal (watch_lost_after_cd). The reminder is "
        "recorded for the chat's next start; restarting or resuming the chat delivers it now. Re-run "
        "xdev ai --enable-claude-hook --claude-home <profile> on the receiving device to install the CwdChanged "
        "re-supply. Keep this letter ID; do not resend."),
    "watch_unconfirmed": (
        "The signal was written, but xdev has not confirmed that the chat's engine is still watching it "
        "(watch_unconfirmed). The reminder is also recorded for the chat's next start; restarting or resuming the "
        "chat delivers it now. Check the original letter ID later; do not resend."),
    "listener_unverified": (
        "The signal was written without an attested live engine process (listener_unverified). The reminder is "
        "recorded for the chat's next start. Check the original letter ID later; do not resend."),
}
HOOK_QUEUE_NEXT = (
    "This chat's Claude profile has the xdev file hook (documented-file-hook-v1), which delivers letters sent with "
    "--queue in real time. This letter asked for immediate delivery, which the running Claude version does not "
    "accept from xdev. Send to this chat with --queue (or have it read its inbox); activating the desktop window "
    "is not needed.")


# ---------------------------------------------------------------- small helpers

def _fs(path):
    from src.adapters import claude_file_hook
    return claude_file_hook._fs_path(path)


def _num(value):
    return float(value) if isinstance(value, (int, float)) and value > 0 else None


def _iso(epoch):
    try:
        return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat(timespec="milliseconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _epoch(text):
    if not isinstance(text, str) or not text:
        return None
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()


def cwd_key(cwd):
    """Short hash of a normalized working directory; the path itself is never stored."""
    if not isinstance(cwd, str) or not cwd or len(cwd) > 32768 or "\x00" in cwd:
        return None
    try:
        norm = os.path.normcase(os.path.abspath(cwd))
    except (OSError, ValueError):
        return None
    return hashlib.sha256(norm.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def engine_version(environ=None):
    """x.y.z of the running Claude engine: CLAUDE_CODE_EXECPATH (...\\claude-code\\<x.y.z>\\...) or its PE version."""
    env = os.environ if environ is None else environ
    raw = env.get("CLAUDE_CODE_EXECPATH") or ""
    if not isinstance(raw, str) or not raw or len(raw) > 4096 or "\x00" in raw:
        return None
    from src.adapters.recipe_guidance import numeric_version
    match = _EXECPATH_VERSION.search(raw)
    if match:
        return numeric_version(match.group(1))
    if PureWindowsPath(raw).name.lower() != "claude.exe":
        return None
    try:
        from src.adapters import claude_profile
        pe = claude_profile._file_version(raw)
    except Exception:
        return None
    parts = pe.split(".")[:3] if isinstance(pe, str) else []
    return numeric_version(".".join(parts)) if len(parts) == 3 else None


# ---------------------------------------------------------------- sidecars (state dir, one set per pulse key)

def sidecar(root, pulse_key, suffix):
    from src.adapters import claude_file_hook
    if not isinstance(pulse_key, str) or not _HEX64.fullmatch(pulse_key) or suffix not in SIDECARS:
        raise ValueError("Invalid hook sidecar")
    return claude_file_hook._state_dir(root) / (pulse_key + suffix)


def _read_json(path):
    try:
        fp = _fs(path)
        info = os.lstat(fp)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > SIDECAR_MAX
                or getattr(info, "st_file_attributes", 0) & 0x400):
            return {}
        with open(fp, "rb") as handle:
            data = json.loads(handle.read(SIDECAR_MAX + 1).decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def _write_json(path, data):
    temp = None
    try:
        encoded = json.dumps(data, separators=(",", ":"), sort_keys=True).encode("utf-8")
        if len(encoded) > SIDECAR_MAX:
            return False
        directory = _fs(path.parent)
        os.makedirs(directory, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=directory, prefix=".xdev-hookstate-", suffix=".tmp")
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
        os.replace(temp, _fs(path))
        temp = None
        return True
    except Exception:
        return False
    finally:
        if temp is not None:
            try:
                os.unlink(temp)
            except OSError:
                pass


def read_supply(root, pulse_key):
    try:
        return _read_json(sidecar(root, pulse_key, ".supply.json"))
    except ValueError:
        return {}


def read_seen(root, pulse_key):
    try:
        return _read_json(sidecar(root, pulse_key, ".seen.json"))
    except ValueError:
        return {}


def record_touch(root, pulse_key, event="SessionStart"):
    """R06 (F2): a hook is about to touch this pulse without writing a letter's signal (SessionStart, also on /compact
    and /clear, or a registration). Written before the touch; never raises."""
    try:
        return _write_json(sidecar(root, pulse_key, ".touch.json"),
                           {"v": 1, "at": time.time(), "event": event if event in EVENTS else "other"})
    except Exception:
        return False


def read_touch(root, pulse_key):
    """(time, event) of the last non-signal touch of this pulse, or None."""
    try:
        data = _read_json(sidecar(root, pulse_key, ".touch.json"))
    except ValueError:
        return None
    at = _num(data.get("at"))
    return (at, data.get("event") if data.get("event") in EVENTS else "other") if at else None


def record_supply(root, pulse_key, event, cwd, transcript=None, *, version=None, session=None):
    """A synchronous hook just handed this pulse to the engine as its watch path (SessionStart or CwdChanged).

    P4 (3): the record is (time, cwd hash, session); it is written after the watch path was printed."""
    try:
        path = sidecar(root, pulse_key, ".supply.json")
        prev = _read_json(path)
        now = time.time()
        rec = {"v": 1, "at": now, "event": event, "cwd": cwd_key(cwd),
               "session": session if isinstance(session, str) and len(session) == 36 else prev.get("session")}
        if event == "SessionStart":
            rec["engine_version"] = version
            rec["transcript"] = str(transcript) if transcript else None
        else:
            rec["engine_version"] = prev.get("engine_version")
            rec["transcript"] = prev.get("transcript")
            rec["cwd_resupplied_at"] = now
        return _write_json(path, {k: v for k, v in rec.items() if v is not None})
    except Exception:
        return False


def record_seen(root, pulse_key, event, *, mode="sync", matched=False):
    """Per-registration 'last event seen' timestamps (benign last-writer-wins across concurrent hooks)."""
    try:
        path = sidecar(root, pulse_key, ".seen.json")
        rec = _read_json(path)
        now = time.time()
        rec.update(v=1, last_event=event if event in EVENTS else "other", last_mode=mode, last_event_at=now)
        if event == "FileChanged" and matched:
            rec["file_changed_at"] = now
        if mode == "wait":
            rec["wait_seen_at"] = now
        return _write_json(path, rec)
    except Exception:
        return False


def remove_sidecars(root, pulse_key):
    for suffix in SIDECARS:
        try:
            os.unlink(_fs(sidecar(root, pulse_key, suffix)))
        except (OSError, ValueError):
            pass


def note_invocation(root, payload, ctx, code, *, mode):
    """One bounded diagnostic line per hook call (event, mode, matched, rc, pulse-key prefix; no paths)."""
    try:
        from src.adapters import claude_file_hook
        event = payload.get("hook_event_name") if isinstance(payload, dict) else None
        event = event if event in EVENTS else "other"
        pk = ctx.get("pk") if isinstance(ctx.get("pk"), str) and _HEX64.fullmatch(ctx["pk"]) else ""
        matched = 1 if ctx.get("matched") else 0
        detail = f"ev={event} mode={mode} m={matched} rc={int(code)} pk={pk[:16]}"
        if ctx.get("exit"):
            detail += f" exit={str(ctx['exit'])[:24]}"
        claude_file_hook._record_hook_diagnostic(root, "hook_call", detail)
        if pk and mode != "wait":
            record_seen(root, pk, event, mode=mode, matched=bool(matched))
        watch = ctx.get("watch")
        if pk and watch:
            record_supply(root, pk, event, watch.get("cwd"), watch.get("transcript"), version=watch.get("version"),
                          session=watch.get("session"))
    except Exception:
        pass


def pulse_key_of_watch(output):
    """Pulse key named by a hook's watchPaths output, or None."""
    try:
        paths = output["hookSpecificOutput"]["watchPaths"]
        name = Path(paths[0]).name
        if len(paths) == 1 and name.endswith(".pulse") and _HEX64.fullmatch(name[:-6]):
            return name[:-6]
    except (KeyError, TypeError, IndexError):
        pass
    return None


# ---------------------------------------------------------------- CwdChanged watch re-supply (sync, read-only)

def _registered_readonly(root, session, norm_home, pulse_key):
    """True/False from the profile store without writing; None when the store is busy (the pulse then decides)."""
    from src.adapters import claude_file_hook as hook
    try:
        db = hook._profile_db(root, write=False, timeout=0.25)
    except sqlite3.OperationalError:
        return None
    if db is None:
        return pulse_key in hook._valid_pending_reg_pulse_keys(root) or False
    try:
        with db:
            cols = {r[1] for r in db.execute("PRAGMA table_info(opted_profiles)").fetchall()}
            moved = "p.migrated_to IS NOT NULL" if "migrated_to" in cols else "0"
            row = db.execute(
                "SELECT r.pulse_key FROM registrations r JOIN opted_profiles p ON p.norm_home = r.norm_home "
                f"WHERE r.session=? AND r.norm_home=? AND (p.enabled=1 OR {moved})",
                (session, norm_home)).fetchone()
    except sqlite3.OperationalError:
        return None
    finally:
        db.close()
    if row is not None:
        return row[0] == pulse_key
    return pulse_key in hook._valid_pending_reg_pulse_keys(root)


def cwd_watch_output(root, profile, session, transcript):
    """Synchronous CwdChanged: hand the engine this chat's existing pulse again. No database writes; never raises.

    Returns (pulse_key, output) or (None, None). The engine replaces its dynamic watch list with what CwdChanged
    hooks return, so silence here would leave the chat unwatched after a persistent cd.
    """
    try:
        from src.adapters import claude_file_hook as hook
        arg_res, arg_norm = hook._norm_profile(profile)
        env_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
        actual_res, actual_norm = arg_res, arg_norm
        if env_dir:
            try:
                actual_res, actual_norm = hook._norm_profile(env_dir)
            except (OSError, ValueError):
                pass
        if not Path(transcript).resolve().is_relative_to((actual_res / "projects").resolve()):
            return None, None
        pulse_key = hook._pulse_key(actual_norm, session)
        pulse = hook._state_dir(root) / (pulse_key + ".pulse")
        info = os.lstat(hook._fs_path(pulse))
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & 0x400):
            return None, None
        if _registered_readonly(root, session, actual_norm, pulse_key) is False:
            return None, None
        return pulse_key, {"hookSpecificOutput": {"hookEventName": "CwdChanged", "watchPaths": [str(pulse)]}}
    except Exception:
        return None, None


# ---------------------------------------------------------------- settings and transcript (read-only, bounded)

def _our_items(raw_home, events):
    from src.adapters import claude_file_hook as hook
    try:
        path = Path(raw_home) / "settings.json"
        info = os.lstat(path)
        if (not stat.S_ISREG(info.st_mode) or info.st_size > SETTINGS_MAX
                or getattr(info, "st_file_attributes", 0) & 0x400):
            return []
        data = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
    except (OSError, ValueError, UnicodeError, TypeError):
        return []
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return []
    found = []
    for event in events:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                found.extend((event, h) for h in group["hooks"] if hook._is_our_hook_item(h))
    return found


def cwd_hook_installed(raw_home):
    return any("--check-backlog" not in item["args"] and not item.get("asyncRewake")
               for _, item in _our_items(raw_home, ("CwdChanged",)))


def wait_hook_installed(raw_home):
    return any("--wait-mail" in item["args"] for _, item in _our_items(raw_home, ("SessionStart", "Stop")))


def transcript_latest_cwd(transcript):
    """(epoch, cwd hash) of the newest transcript entry that carries a cwd, from a bounded tail read."""
    if not isinstance(transcript, str) or not transcript:
        return None
    try:
        fp = _fs(Path(transcript))
        size = os.stat(fp).st_size
        start = max(0, size - TRANSCRIPT_TAIL)
        with open(fp, "rb") as handle:
            handle.seek(start)
            data = handle.read(TRANSCRIPT_TAIL)
    except OSError:
        return None
    lines = data.split(b"\n")
    if start > 0:
        lines = lines[1:]
    for raw in reversed(lines):
        if b'"cwd"' not in raw:
            continue
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        when = _epoch(entry.get("timestamp"))
        key = cwd_key(entry.get("cwd"))
        if when is not None and key:
            return when, key
    return None


def _process_alive(pid, start):
    try:
        from src.adapters import official_channel
        found = official_channel._process(int(pid))
        return bool(found and str(found.get("start")) == str(start))
    except (TypeError, ValueError, OSError):
        return False


def wait_hook_state(root, slot):
    pulse_key = slot.get("pulse_key")
    try:
        lease = _read_json(sidecar(root, pulse_key, ".waiter.json"))
    except ValueError:
        lease = {}
    if lease.get("pid") and _process_alive(lease.get("pid"), lease.get("start")):
        return "armed"
    return "installed" if wait_hook_installed(slot.get("raw_home")) else "not_installed"


def listener_view(root, slot):
    """Honest listener facts for a ready slot whose pulse was just written; never the blanket 'live'."""
    out = {}
    live = slot.get("engine_state") == "live"
    try:
        pulse_key = slot.get("pulse_key")
        supply = read_supply(root, pulse_key)
        seen = read_seen(root, pulse_key)
        if supply.get("engine_version"):
            out["host_version"] = supply["engine_version"]
        out["wait_hook"] = wait_hook_state(root, slot)
        supply_at = _num(supply.get("at"))
        if supply_at:
            out["watch_supplied_at"] = _iso(supply_at)
            out["watch_supplied_by"] = supply.get("event") if supply.get("event") in EVENTS else "other"
        file_changed = _num(seen.get("file_changed_at"))
        if file_changed:
            out["watch_last_seen_at"] = _iso(file_changed)
        if not live:
            out["listener_state"] = "listener_unverified"
            return out
        state = "watch_unconfirmed"
        latest = transcript_latest_cwd(supply.get("transcript")) if supply_at else None
        if (latest and latest[0] > supply_at + CWD_SLACK_SECONDS and supply.get("cwd")
                and latest[1] != supply["cwd"]):
            state = "watch_lost_after_cd"
        elif supply_at and cwd_hook_installed(slot.get("raw_home")):
            state = "watch_expected"
        out["listener_state"] = state
    except Exception:
        out.setdefault("listener_state", "watch_unconfirmed" if live else "listener_unverified")
    return out


def signal_next_action(view):
    state = view.get("listener_state")
    text = SIGNAL_NEXT.get(state, SIGNAL_NEXT["watch_unconfirmed"])
    if view.get("wait_hook") == "armed" and state in ("watch_lost_after_cd", "watch_unconfirmed"):
        text += " xdev's resident wait hook is armed for this chat, so it can still be reminded without a restart."
    return text


def recorded_engine_version(root, session, claude_home=None):
    """Engine version captured at this chat's hook registration (read-only), or None."""
    try:
        from src.adapters import claude_file_hook
        slot = claude_file_hook.lookup_slot(root, session, claude_home, in_delivery_process=claude_home is None)
        if slot.get("state") != "ready":
            return None
        return read_supply(root, slot["pulse_key"]).get("engine_version")
    except Exception:
        return None


def hook_route(root, session, claude_home=None):
    """Read-only: this chat's profile has a ready, unretired xdev file-hook slot (and whether it is verified)."""
    try:
        from src.adapters import claude, claude_file_hook, recipes
        slot = claude_file_hook.lookup_slot(root, session, claude_home, in_delivery_process=True, allow_merge=False)
        if slot.get("state") != "ready":
            return None
        decision = recipes.decide(root, "claude", session, scope=slot["scope"], baseline=claude.BASELINE_RECIPE,
                                  observed=claude.FILE_HOOK_RECIPE)
        if decision.get("state") == "retired":
            return None
        route = {"route": claude.FILE_HOOK_RECIPE, "requires": "--queue",
                 "verified": decision.get("state") == "canonical",
                 "wait_hook": "installed" if wait_hook_installed(slot.get("raw_home")) else "not_installed"}
        version = read_supply(root, slot["pulse_key"]).get("engine_version")
        if version:
            route["host_version"] = version
        return route
    except Exception:
        return None


# ---------------------------------------------------------------- announcement ledger (messages.sqlite3)

def announcement_cause(route, now, arrived, *, newest=True, startup_before=None, waiting_before=None,
                       watch_since=None):
    """R06: why this claim reminded the chat of one letter (see CAUSES), decided at claim time on the receiver's clock.

    newest: this letter is the newest one the chat had received when the claim started, in this claim or not (an
    event that also claims older letters was caused by the newest one; refute3 B1: so was one that claims only an
    older letter after a newer letter had arrived and been taken by another route, such as the pipe; the older ones
    were swept up), and (refute4 X1) the last signal written for the chat before the claim was this letter's own
    (its arrival or its own re-signal), so a claim that another letter's re-signal caused sweeps up every letter it
    takes, the newest included. startup_before: the wait hook started on SessionStart at this time, so
    a letter that was already waiting is a startup reminder. waiting_before: the wait hook started on a turn's Stop at
    this time, so a letter that was already waiting was found because the turn ended (swept up), not because it
    arrived (refute1 B2). watch_since: (time, event) of the watch supply the engine is using; a letter that arrived
    before it was not announced by its own arrival."""
    if route in ROUTE_CAUSES:
        return ROUTE_CAUSES[route]
    if route == "wait-hook" and startup_before is not None and (arrived is None or arrived <= startup_before):
        return "startup"
    if route == "wait-hook" and waiting_before is not None and (arrived is None or arrived <= waiting_before):
        return "swept_up"
    if not newest:
        return "swept_up"
    if route == "file-changed" and watch_since and arrived is not None and arrived < watch_since[0]:
        return "startup" if watch_since[1] == "SessionStart" else "swept_up"
    if arrived is not None and -CLOCK_SLACK_SECONDS <= now - arrived <= ARRIVAL_WINDOW_SECONDS:
        return "arrival"
    return "swept_up"


def newest_letter(db, session):
    """R06 (refute3 B1): the newest letter (seq) this chat is known to have received, read inside a claim's own
    transaction before anything is cleaned: its hook notice rows (announced or not) and any route's announcement row.
    A claim that starts after a newer letter arrived cannot be told apart from one that newer letter's signal (or the
    pipe that took it) caused, so an older letter it claims is not recorded as reminded by its own arrival. None when
    nothing is known."""
    found = None
    for sql in ("SELECT MAX(seq) FROM claude_file_hook_notices WHERE session=?",
                "SELECT MAX(seq) FROM claude_hook_announcements WHERE session=?"):
        try:
            row = db.execute(sql, (session,)).fetchone()
        except (sqlite3.Error, TypeError, ValueError):
            continue
        if row and row[0] is not None and (found is None or int(row[0]) > found):
            found = int(row[0])
    return found


def _signal_columns(db):
    try:
        return {r[1] for r in db.execute("PRAGMA table_info(claude_hook_signals)").fetchall()}
    except sqlite3.Error:
        return set()


def prune_signals(db, now=None):
    """R06: drop signal rows older than the ledger retention or naming a letter no longer in the mailbox (a missing row
    only makes a later claim under-claim). Inside the caller's transaction; never raises."""
    now = time.time() if now is None else now
    try:
        db.execute("DELETE FROM claude_hook_signals WHERE at < ?", (now - LEDGER_KEEP_SECONDS,))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages'").fetchone():
            db.execute("DELETE FROM claude_hook_signals WHERE seq NOT IN (SELECT seq FROM messages)")
    except (sqlite3.Error, TypeError, ValueError):
        pass


def note_signal(db, session, seq, now=None, *, kind="arrival"):
    """R06 (refute4 X1): inside a signal writer's transaction (the one that records the letter's notice row), before
    it writes the chat's pulse: the last signal for this chat is now this letter's, with its kind (F3): 'arrival' for
    the letter's own arrival signal, 'resignal' for one written for it later (wake recovery, a late reply after the
    wait ended, the pipe giving its claim back on a later check). A claim reads it (last_signal_info) to tell which
    letter's signal caused it and whether that was an arrival. Never breaks the caller."""
    kind = kind if kind in SIGNAL_KINDS else "resignal"
    try:
        db.execute("SAVEPOINT xdev_hook_signal")
    except sqlite3.Error:
        return
    try:
        stamp = time.time() if now is None else now
        db.execute(SIGNAL_DDL)
        if "kind" not in _signal_columns(db):
            db.execute("ALTER TABLE claude_hook_signals ADD COLUMN kind TEXT")
        prune_signals(db, stamp)
        db.execute("INSERT OR REPLACE INTO claude_hook_signals(session, seq, at, kind) VALUES (?,?,?,?)",
                   (session, int(seq), stamp, kind))
        db.execute("RELEASE xdev_hook_signal")
    except (sqlite3.Error, TypeError, ValueError):
        try:
            db.execute("ROLLBACK TO xdev_hook_signal")
            db.execute("RELEASE xdev_hook_signal")
        except sqlite3.Error:
            pass


def last_signal_info(db, session):
    """R06: {'seq', 'at', 'kind'} of the signal written last for this chat (kind None for a row written before kinds
    were recorded), read inside a claim's own transaction; None when none was recorded (no table yet, or a signal
    written by an older xdev)."""
    try:
        cols = _signal_columns(db)
        if not cols:
            return None
        row = db.execute("SELECT seq, at, " + ("kind" if "kind" in cols else "NULL")
                         + " FROM claude_hook_signals WHERE session=?", (session,)).fetchone()
    except (sqlite3.Error, TypeError, ValueError):
        return None
    if not row or row[0] is None:
        return None
    return {"seq": int(row[0]), "at": _num(row[1]), "kind": row[2] if row[2] in SIGNAL_KINDS else None}


def last_signal(db, session):
    """R06 (refute4 X1): the letter (seq) whose signal was written last for this chat, or None (see last_signal_info)."""
    info = last_signal_info(db, session)
    return info["seq"] if info else None


def arrival_signal_seq(db, session):
    """R06 (F3, F5): the letter whose own ARRIVAL signal was the last signal written for this chat, else 0, which no
    letter has: the last signal was a re-signal (wake recovery, a late reply after its wait, a later pipe give-back),
    has no recorded kind, or no signal row exists (an older writer during an upgrade). A hook claim passes it as
    signal_seq, so without a known arrival signal no letter it takes is recorded as an arrival (under-claim)."""
    info = last_signal_info(db, session)
    return info["seq"] if info and info.get("kind") == "arrival" else 0


def _arrived(db, seq):
    try:
        row = db.execute("SELECT received_at FROM messages WHERE seq=?", (int(seq),)).fetchone()
    except (sqlite3.Error, TypeError, ValueError):
        return None
    return _epoch(row[0]) if row else None


def log_announcements(db, session, items, route, instance, now=None, *, trigger_seq=None, startup_before=None,
                      waiting_before=None, watch_since=None, signal_seq=None):
    """Inside the caller's write transaction: one ledger row per announced notice, with its cause. Never breaks the
    claim. trigger_seq is the newest letter the chat had received when the claim started: the newest of the claim or
    a newer one (newest_letter) another route had taken. signal_seq (refute4 X1) is the letter whose signal was
    written last before the claim (last_signal); a hook claim passes it, the pipe's own claim does not (its note is
    written for that letter). Only a letter that is both may be an arrival (see announcement_cause)."""
    if route not in ROUTES or not items:
        return
    now = time.time() if now is None else now
    try:
        db.execute("SAVEPOINT xdev_hook_ledger")
    except sqlite3.Error:
        return
    try:
        db.execute(LEDGER_DDL)
        db.execute(CAUSE_DDL)
        db.execute("DELETE FROM claude_hook_announcements WHERE at < ?", (now - LEDGER_KEEP_SECONDS,))
        db.execute("DELETE FROM claude_hook_announcement_causes WHERE at < ?", (now - LEDGER_KEEP_SECONDS,))
        for seq, message_id in items:
            added = db.execute("INSERT OR IGNORE INTO claude_hook_announcements VALUES (?,?,?,?,?,?)",
                               (session, int(seq), str(message_id), route, instance or "", now)).rowcount
            if added != 1:
                continue
            arrived = _arrived(db, seq)
            cause = announcement_cause(route, now, arrived, startup_before=startup_before,
                                       waiting_before=waiting_before, watch_since=watch_since,
                                       newest=((trigger_seq is None or int(seq) == int(trigger_seq))
                                               and (signal_seq is None or int(seq) == int(signal_seq))))
            db.execute("INSERT OR REPLACE INTO claude_hook_announcement_causes VALUES (?,?,?,?,?,?,?)",
                       (session, int(seq), route, instance or "", cause, arrived, now))
        db.execute("RELEASE xdev_hook_ledger")
    except (sqlite3.Error, TypeError, ValueError):
        try:
            db.execute("ROLLBACK TO xdev_hook_ledger")
            db.execute("RELEASE xdev_hook_ledger")
        except sqlite3.Error:
            pass


def notice_view(db, session, seq):
    """Read-only facts for msg status: whether xdev's hook announced this letter, every announcement in time order
    with its route, time and cause (R06), the first route and time (older readers), and the receiver's clock now."""
    try:
        tables = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('claude_file_hook_notices','claude_hook_announcements','claude_hook_announcement_causes')").fetchall()}
        view = {"announced": False, "signal_recorded": False}
        if "claude_file_hook_notices" in tables:
            row = db.execute("SELECT MAX(announced), COUNT(*) FROM claude_file_hook_notices WHERE session=? AND seq=?",
                             (session, seq)).fetchone()
            if row and row[1]:
                view.update(signal_recorded=True, announced=bool(row[0]))
        if "claude_hook_announcements" in tables:
            if "claude_hook_announcement_causes" in tables:
                rows = db.execute(
                    "SELECT a.route, a.at, c.cause FROM claude_hook_announcements a "
                    "LEFT JOIN claude_hook_announcement_causes c ON c.session=a.session AND c.seq=a.seq "
                    "AND c.route=a.route AND c.instance=a.instance "
                    "WHERE a.session=? AND a.seq=? ORDER BY a.at, a.rowid", (session, seq)).fetchall()
            else:
                rows = [(r[0], r[1], None) for r in db.execute(
                    "SELECT route, at FROM claude_hook_announcements WHERE session=? AND seq=? ORDER BY at, rowid",
                    (session, seq)).fetchall()]
            rows = [r for r in rows if r[0] in ROUTES and _iso(r[1])]
            if rows:
                view.update(announced=True, signal_recorded=True, first_route=rows[0][0],
                            first_announced_at=_iso(rows[0][1]), routes=sorted({r[0] for r in rows}),
                            announcements=[{"route": r[0], "at": _iso(r[1]),
                                            "cause": r[2] if r[2] in CAUSES else "unrecorded"}
                                           for r in rows[:ANNOUNCEMENTS_MAX]])
        view["observed_at"] = _iso(time.time())
        return view
    except sqlite3.Error:
        return None


# ---------------------------------------------------------------- honest wake classification for senders

def _announcement_items(notice):
    """Ordered [{route, at, cause}] from a receiver view. A view from an older receiver (first route and time only)
    and a ledger row written before causes were recorded have cause 'unrecorded'; a route that fixes its own cause
    (startup-backlog, cwd-backlog) always has that cause, whatever a report says (R06 O3)."""
    raw = notice.get("announcements") if isinstance(notice, dict) else None
    items = []
    if isinstance(raw, list) and raw:
        for item in raw[:ANNOUNCEMENTS_MAX]:
            if isinstance(item, dict) and item.get("route") in ROUTES and _epoch(item.get("at")) is not None:
                items.append({"route": item["route"], "at": item["at"],
                              "cause": item.get("cause") if item.get("cause") in CAUSES else "unrecorded"})
    elif (isinstance(notice, dict) and notice.get("first_route") in ROUTES
          and _epoch(notice.get("first_announced_at")) is not None):
        items.append({"route": notice["first_route"], "at": notice["first_announced_at"], "cause": "unrecorded"})
        if notice["first_route"] == "native-pipe" and "native-pipe-admitted" in (notice.get("routes") or ()):
            items.append({"route": "native-pipe-admitted", "at": notice["first_announced_at"], "cause": "unrecorded"})
    for item in items:
        item["cause"] = ROUTE_CAUSES.get(item["route"], item["cause"])
    return sorted(items, key=lambda i: _epoch(i["at"]))


def _reminders(items):
    """The reminders the chat actually got. The pipe's claim alone is not one; its admitted row (the note's marker
    reached the original transcript) is, at the claim's time and with the claim's cause."""
    claim = next((i for i in items if i["route"] == "native-pipe"), None)
    shown = []
    for item in items:
        if item["route"] == "native-pipe":
            continue
        if item["route"] == "native-pipe-admitted":
            base = claim or item
            shown.append({"route": "native-pipe", "at": base["at"], "cause": base["cause"]})
        else:
            shown.append(dict(item))
    return sorted(shown, key=lambda i: _epoch(i["at"]))


def _take_up(notice, state, read_at):
    """(epoch, key, value) of the earliest take-up the receiver reported for a read or replied letter: its read
    (read_at) or, for a replied letter, the addressed chat's own reply (replied_at, the receiver's clock; refute1 B1:
    a chat can answer from the inbox listing without msg read). None when neither time is reported."""
    found = None
    pairs = [("read_at", read_at)]
    if state == "replied" and isinstance(notice, dict):
        pairs.append(("replied_at", notice.get("replied_at")))
    for key, value in pairs:
        when = _epoch(value)
        if when is not None and (found is None or when < found[0]):
            found = (when, key, value)
    return found


def classify(notice, state, *, read_at=None, received_at=None, as_of=None):
    """R06 sender verdict from a receiver's announcement records, or None when no reminder reached the chat.

    woken=True only when the first reminder was caused by this letter's arrival (cause 'arrival' on a route an arrival
    can trigger and, when the letter's receiver-side arrival time is known, no earlier than it and within
    ARRIVAL_WINDOW_SECONDS of it), and only while nothing shows that the chat failed to take it up: taken up (read,
    or for a replied letter read or replied) within TAKE_UP_SECONDS of the reminder with that time reported (or still
    unread inside that window, on the receiver's clock), and not reminded again before. A reminder after the take-up
    did not cause it. Without such a reminder: a startup reminder is reminded_on_next_start, a cwd-backlog or
    swept-up one reminded_later (both woken=False), and an older ledger row without a cause wake_cause_unrecorded
    (unconfirmed). Every verdict names its route and time; with several reminders, wake_routes lists all of them in
    time order."""
    if state not in ("read", "replied", "pending_wake"):
        return None
    shown = _reminders(_announcement_items(notice))
    if not shown:
        return None
    arrived = _epoch(received_at)
    read = state in ("read", "replied")
    taken = _take_up(notice, state, read_at) if read else None

    def realtime(item):
        if item["cause"] != "arrival" or item["route"] not in ARRIVAL_ROUTES:
            return False
        if arrived is None:
            return False  # R06 (Codex O1): without the arrival time the window cannot be checked (fails closed below)
        delta = _epoch(item["at"]) - arrived
        return -CLOCK_SLACK_SECONDS <= delta <= ARRIVAL_WINDOW_SECONDS + CLOCK_SLACK_SECONDS

    def inconsistent(issue, item):
        return {"woken": "unconfirmed", "retry": "none", "reason": "wake_report_inconsistent", "report_issue": issue,
                "wake_route": item["route"], "announced_at": item["at"]}

    if taken is not None:
        # A reminder recorded after the chat had already taken the letter up did not cause the take-up.
        before = [i for i in shown if _epoch(i["at"]) <= taken[0] + CLOCK_SLACK_SECONDS]
        if not before:
            return {"woken": False, "retry": "none", "reason": "read_without_wake",
                    "reminded_after": {"route": shown[0]["route"], "at": shown[0]["at"]}, taken[1]: taken[2]}
        shown = before
    extra = {"wake_routes": [dict(i) for i in shown]} if len(shown) > 1 else {}
    # R06 (Codex O1, AG-02): a report that contradicts itself or lacks what the verdict needs never yields woken=True.
    # Only a reminder recorded as an arrival (before any reported take-up) can be judged a wake, so only then are the
    # report's own facts checked.
    lead_arrival = shown[0] if shown[0]["cause"] == "arrival" and shown[0]["route"] in ARRIVAL_ROUTES else None
    if lead_arrival is not None:
        if notice.get("announced") is False:
            return {**inconsistent("announced_false", lead_arrival), **extra}
        if arrived is None:
            return {**inconsistent("arrival_time_missing", lead_arrival), **extra}
        seen = _epoch(notice.get("observed_at"))
        if seen is not None and seen < _epoch(lead_arrival["at"]) - CLOCK_SLACK_SECONDS:
            return {**inconsistent("observed_before_reminder", lead_arrival), **extra}
    # refute3 O3: only the chat's first reminder can be the one its arrival caused; after a startup or later reminder,
    # a reminder marked as an arrival did not wake it (no real route produces that order; judged by the first one).
    index = 0 if realtime(shown[0]) else None
    if index is None:
        lead = shown[0]
        base = {"wake_route": lead["route"], "announced_at": lead["at"], **extra}
        if lead["cause"] == "startup":
            return {"woken": False, "retry": "none", "reason": "reminded_on_next_start", **base}
        if lead["cause"] == "unrecorded":
            return {"woken": "unconfirmed", "retry": "none", "reason": "wake_cause_unrecorded", **base}
        cause = lead["cause"] if lead["cause"] in ("cwd_backlog", "swept_up") else "swept_up"
        return {"woken": False, "retry": "none", "reason": "reminded_later", "reminder_cause": cause, **base}
    first = shown[index]
    at = _epoch(first["at"])
    base = {"wake_route": first["route"], "announced_at": first["at"], **extra}
    # (shown holds only reminders up to the take-up when its time is known, so every later one here came before it)
    again = next((i for i in shown[index + 1:] if not realtime(i)), None)
    if again is not None:
        return {"woken": "unconfirmed", "retry": "none", "reason": "realtime_reminder_not_taken_up", **base,
                "reminded_again_route": again["route"], "reminded_again_at": again["at"]}
    if read:
        if taken is None:
            # refute1 B1: replied, but neither the read nor the reply time was reported; prompt take-up is unknown.
            return {"woken": "unconfirmed", "retry": "none", "reason": "realtime_take_up_unreported", **base}
        if taken[0] - at > TAKE_UP_SECONDS:
            return {"woken": "unconfirmed", "retry": "none", "reason": "realtime_read_late", **base,
                    taken[1]: taken[2]}
        done = {"replied_at": taken[2]} if taken[1] == "replied_at" else {}
        return {"woken": True, "retry": "none", "reason": "woken_realtime", **base, **done,
                "wake_source": "receiver_announcement_ledger"}
    # R06 (Codex O1, AG-02): "still unread inside the window" is judged on the receiver's own clock only (its
    # observation time); the sender's clock (as_of) is never compared with the receiver's reminder time.
    checked = notice.get("observed_at")
    now = _epoch(checked)
    if now is None:
        return {**inconsistent("observation_time_missing", first), **extra}
    if now - at > TAKE_UP_SECONDS:
        return {"woken": "unconfirmed", "retry": "none", "reason": "realtime_reminder_unread", **base,
                "checked_at": checked}
    return {"woken": True, "retry": "none", "reason": "woken_realtime_unread", **base,
            "wake_source": "receiver_announcement_ledger"}


def v1_report(view, *, read_at=None, received_at=None, read_scope=None):
    """An older sender's wake-source report (v1 keys only), conservative: it names a first route and time only when
    this receiver's own verdict is a realtime wake taken up in time, or a startup-backlog reminder, so an older
    sender's route-only rule cannot over-claim. Without such a verdict it keeps only announced/signal_recorded.
    read_scope (R06 Codex O2): when the caller passes it, only a 'session' read is the chat's take-up."""
    if not isinstance(view, dict):
        return None
    if read_scope is not None and read_scope != "session":
        read_at = None
    out = {k: view[k] for k in ("announced", "signal_recorded") if k in view}
    shown = _reminders(_announcement_items(view))
    if not shown:
        return {k: view[k] for k in ("announced", "signal_recorded", "first_route", "first_announced_at", "routes")
                if k in view}
    state = "read" if read_at else "replied" if _epoch(view.get("replied_at")) is not None else "pending_wake"
    # R06 (AG-02): judged as of the receiver's own observation time (never a missing or a sender's clock).
    verdict = classify(view, state, read_at=read_at, received_at=received_at, as_of=view.get("observed_at")) or {}
    route, at = verdict.get("wake_route"), verdict.get("announced_at")
    if verdict.get("woken") is True and route and at:
        routes = ["native-pipe", "native-pipe-admitted"] if route == "native-pipe" else [route]
        out.update(first_route=route, first_announced_at=at, routes=routes)
    elif verdict.get("reason") == "reminded_on_next_start" and route == "startup-backlog" and at:
        out.update(first_route=route, first_announced_at=at, routes=[route])
    return out


def _pipe_unverified(notice, retry, as_of, sent=None):
    """The pipe wrote its new-mail note (shared claim) but its marker was not seen in the original transcript. Carries
    the note's time and, while unread, how long it has waited (refute1 B3: past TAKE_UP_SECONDS the sender's feedback
    names alternatives, as for an unconsumed hook signal). waited_seconds is the larger of the receiver's own age of
    the note (its clock now minus the note's time) and the sender's age of the send (as_of minus the attempt's time),
    so neither side's clock is compared with the other's."""
    out = {"woken": "unconfirmed", "retry": retry, "reason": "pipe_notice_unverified", "wake_route": "native-pipe"}
    claim = next((i for i in _announcement_items(notice) if i["route"] == "native-pipe"), None)
    if claim:
        out["announced_at"] = claim["at"]
    if retry == "on_next_start":
        ages = []
        at, observed = _epoch(out.get("announced_at")), _epoch(notice.get("observed_at"))
        if at is not None and observed is not None:
            ages.append(observed - at)
        start, now = _epoch(sent), _epoch(as_of)
        if start is not None and now is not None:
            ages.append(now - start)
        if ages:
            out["waited_seconds"] = max(0, int(max(ages)))
    return out


def pipe_note_fresh(outcome):
    """True while an unverified pipe note has waited at most TAKE_UP_SECONDS; False when longer or unknown."""
    if not isinstance(outcome, dict) or outcome.get("reason") != "pipe_notice_unverified":
        return False
    waited = outcome.get("waited_seconds")
    return isinstance(waited, int) and waited <= TAKE_UP_SECONDS


OFFLINE_CODES = ("CLAUDE_HOOK_ENGINE_EXITED", "CLAUDE_HOOK_NOT_STARTED")


def _offline_send(judged, code, state):
    """refute2 N2: a letter sent while the chat's engine had exited (or before its listener started) cannot have been
    taken up by a realtime reminder at that time. A wait hook still alive after its chat closed can claim such a
    letter and record an arrival reminder that no running chat saw, so any verdict resting on an arrival reminder
    (woken=True or a realtime_* reason) becomes 'unconfirmed' (reminded_while_chat_offline) with that reminder's
    route and time. Startup and later reminders keep their own verdicts."""
    reason = judged.get("reason") if isinstance(judged.get("reason"), str) else ""
    if judged.get("woken") is not True and not reason.startswith("realtime_"):
        return judged
    out = {"woken": "unconfirmed", "retry": "on_next_start" if state == "pending_wake" else "none",
           "reason": "reminded_while_chat_offline",
           "send_cause": "engine_exited" if code == "CLAUDE_HOOK_ENGINE_EXITED" else "hook_not_started"}
    for key in ("wake_route", "announced_at", "wake_routes", "reminded_again_route", "reminded_again_at", "read_at",
                "replied_at", "checked_at"):
        if key in judged:
            out[key] = judged[key]
    return out


def _pipe_admitted(notice):
    """The receiver's ledger has the pipe's verified admission row (its note's marker reached the transcript)."""
    return any(i["route"] == "native-pipe-admitted" for i in _announcement_items(notice))


def refine_outcome(outcome, state, submission, *, observation=None, as_of=None):
    """Claude letters with a receiver announcement report: woken=True only for a reminder this letter's arrival
    caused and the chat took up in time (classify); next-start, later, late-read and read-only are named."""
    try:
        submission = submission if isinstance(submission, dict) else {}
        attempt = submission.get("native_attempt") or {}
        code = attempt.get("error_code") or submission.get("error_code")
        if not isinstance(outcome, dict):
            return outcome
        obs = observation if isinstance(observation, dict) else {}
        obs = obs.get("evidence") or obs
        notice = ((obs.get("hook_notice") or obs.get("wake_source"))  # P4 (5): wake_source = a remote receiver's report
                  if obs.get("ok") is True and obs.get("scope") == "recipient_mailbox" else None)
        notice = notice if isinstance(notice, dict) else None
        first = notice.get("first_route") if notice else None
        # R06 (Codex O2): only the addressed chat's own read (read_scope 'session') is its take-up; a device-level read
        # (or a read whose scope is not reported) is not, so the verdict cannot rest on it.
        read_at = obs.get("read_at") if obs.get("read_scope") == "session" else None
        judged = (classify(notice, state, read_at=read_at, received_at=obs.get("received_at"), as_of=as_of)
                  if notice else None)
        if judged is None and notice and state == "accepted" and _pipe_admitted(notice):
            # refute2 N1: the pipe's note reached the original transcript (state accepted, placement unknown) but the
            # chat has not read the letter. That is a realtime reminder like any other: true only while the chat is
            # still inside the take-up window on the receiver's clock, then realtime_reminder_unread.
            judged = classify(notice, "pending_wake", received_at=obs.get("received_at"), as_of=as_of)
        if code in OFFLINE_CODES and judged is not None:
            judged = _offline_send(judged, code, state)
        if code not in HOOK_ERROR_CODES:
            # review.11 (I1): a letter that took no hook route at send time (a late reply to a tool_result wait is
            # woken by late_reply) still counts when the receiver's ledger announced this same ID to this same
            # recipient with a route and a time; without that evidence the answer stays as it was.
            same_id = not submission.get("id") or not obs.get("id") or obs.get("id") == submission.get("id")
            if (not same_id or not notice or not notice.get("announced") or not notice.get("first_announced_at")
                    or submission.get("session_status") == "already_read"):
                return outcome
            return judged if judged is not None else outcome
        if state in ("read", "replied"):
            if submission.get("session_status") == "already_read":
                return outcome
            if notice is None:
                return {"woken": "unconfirmed", "retry": "none", "reason": "read_wake_source_unverified"}
            if judged is not None:
                return judged
            if first == "native-pipe":
                # P2: the pipe took the shared claim, but its note's marker was not seen in the original transcript.
                return _pipe_unverified(notice, "none", as_of)
            if notice.get("announced"):
                return {"woken": "unconfirmed", "retry": "none", "reason": "reminded_route_unrecorded"}
            return {"woken": False, "retry": "none", "reason": "read_without_wake"}
        if state != "pending_wake":
            return outcome
        admitted = bool(notice and "native-pipe-admitted" in (notice.get("routes") or ()))
        listener = outcome.get("listener_state")
        signal = code == "CLAUDE_HOOK_SIGNAL_WRITTEN" and outcome.get("reason") == "hook_signal_written"
        # refute1 I1: a letter sent while the engine had exited (or before its listener started) that the receiver
        # has since reminded (e.g. at the chat's start) is described by that reminder, not by the send-time cause
        # (refute2 N2: an arrival reminder of such a letter was already capped by _offline_send above).
        later = code in OFFLINE_CODES
        if judged is not None and (admitted or signal or later):
            if judged.get("woken") is True and listener:
                return {**judged, "listener_state": listener}
            return judged
        if first == "native-pipe":
            return _pipe_unverified(notice, "on_next_start", as_of, attempt.get("observed_at"))
        if not signal:
            return outcome
        if listener == "listener_unverified" or (notice is not None and notice.get("announced")):
            return outcome
        sent, now = _epoch(attempt.get("observed_at")), _epoch(as_of)
        if sent is None or now is None or now - sent < NOT_CONSUMING_SECONDS:
            return outcome
        return {"woken": False, "retry": "on_next_start", "reason": "recipient_not_consuming",
                "listener_state": listener, "waited_seconds": int(now - sent),
                "basis": "notice_not_announced" if notice is not None else "unread_after_window",
                "next_options": ["reminded_at_next_start", "restart_or_resume_chat_delivers_now"]}
    except Exception:
        # R06 (AG-02): an error while refining never lets a positive verdict through (fail closed).
        if isinstance(outcome, dict) and outcome.get("woken") is True:
            return {"woken": "unconfirmed", "retry": "none",
                    "reason": ("read_wake_source_unverified" if state in ("read", "replied")
                               else "wake_verdict_unverified")}
        return outcome


def _when(outcome, key="announced_at"):
    value = outcome.get(key) if isinstance(outcome, dict) else None
    return value if isinstance(value, str) and value else "an unreported time"


def sender_guidance(outcome):
    """(confirmed, next) texts for the hook-specific outcomes above, or None."""
    reason = outcome.get("reason") if isinstance(outcome, dict) else None
    listener = outcome.get("listener_state") if isinstance(outcome, dict) else None
    if reason == "recipient_not_consuming":
        return (f"xdev wrote the addressed chat's file-hook signal {outcome.get('waited_seconds', NOT_CONSUMING_SECONDS)} s "
                "ago and no hook route has consumed it (recipient_not_consuming). The recipient mailbox has the letter.",
                "The chat will be reminded at its next start (SessionStart). Restarting or resuming the addressed chat "
                "in Claude Desktop delivers the reminder now. Keep this letter ID; do not resend.")
    if reason == "woken_realtime_unread":
        return (f"The addressed chat was reminded in real time ({outcome.get('wake_route')} at {_when(outcome)}); it "
                "has not read the letter yet.", "Check this ID later for a read or linked reply. Keep the same letter.")
    if reason == "realtime_reminder_unread":
        return (f"The addressed chat was reminded in real time ({outcome.get('wake_route')} at {_when(outcome)}), but "
                f"it had still not read the letter at {_when(outcome, 'checked_at')}, more than {TAKE_UP_SECONDS} s "
                "later, so whether the reminder woke it is unconfirmed (realtime_reminder_unread). The recipient "
                "mailbox has the letter.", "Check this ID later for a read or linked reply. Keep the same letter.")
    if reason == "realtime_reminder_not_taken_up":
        return (f"The addressed chat was reminded in real time ({outcome.get('wake_route')} at {_when(outcome)}) but "
                f"did not take it up: it was reminded again ({outcome.get('reminded_again_route')} at "
                f"{_when(outcome, 'reminded_again_at')}) and has not read the letter (realtime_reminder_not_taken_up).",
                "Check this ID later for a read or linked reply. Keep the same letter.")
    if reason == "reminded_later":
        return (f"The addressed chat was not woken in real time; it was reminded later ({outcome.get('wake_route')} at "
                f"{_when(outcome)}, {outcome.get('reminder_cause')}) and has not read the letter yet.",
                "Check this ID later for a read or linked reply. Keep the same letter.")
    if reason == "reminded_while_chat_offline":
        cause = ("its file-hook listener had not started (hook_not_started)"
                 if outcome.get("send_cause") == "hook_not_started" else "its engine had exited (engine_exited)")
        again = (f" It was reminded again ({outcome.get('reminded_again_route')} at "
                 f"{_when(outcome, 'reminded_again_at')})." if outcome.get("reminded_again_route") else "")
        return (f"When this letter was sent, the addressed chat was not running: {cause}. The receiving xdev later "
                f"recorded a reminder ({outcome.get('wake_route')} at {_when(outcome)}), but whether it reached a "
                "running chat is unconfirmed (reminded_while_chat_offline)." + again
                + " The recipient mailbox has the letter.",
                "The chat's next start reminds it of this letter; restarting or resuming it in Claude Desktop does "
                "that now. Check this ID later for a read or linked reply. Keep the same letter.")
    if reason == "admitted_placement_unverified":
        return (f"The addressed chat's session accepted xdev's note (at {_when(outcome, 'admitted_at')}), but where it "
                "was placed (the current turn or a later one) and whether the chat took it up are not verified, and "
                "the chat has not read the letter (admitted_placement_unverified). The recipient mailbox has the "
                "letter.", "Check this ID later for a read or linked reply. Keep the same letter.")
    if reason == "admitted_not_taken_up":
        # refute4 X2: any client's current-turn admission (Codex, OpenCode, dsh, a portable host).
        return (f"The addressed chat's host accepted xdev's note into its current turn (at "
                f"{_when(outcome, 'admitted_at')}), but the chat had still not read the letter at "
                f"{_when(outcome, 'checked_at')}, more than {TAKE_UP_SECONDS} s later, so whether the note woke it is "
                "unconfirmed (admitted_not_taken_up): a host's acceptance does not show that the chat ran, for example "
                "while it is paused. The recipient mailbox has the letter.",
                "Check this ID later for a read or linked reply. Keep the same letter; if the chat stays paused, ask "
                "its user to resume it or to have it read its inbox.")
    if reason == "wake_report_inconsistent":
        # R06 (Codex O1, AG-02): the receiver's report lacks a fact the verdict needs or contradicts itself.
        return (f"The receiving xdev recorded a reminder ({outcome.get('wake_route')} at {_when(outcome)}), but its "
                f"report is incomplete or inconsistent ({outcome.get('report_issue') or 'unreported'}), so whether "
                "the reminder woke the chat is unconfirmed (wake_report_inconsistent). The recipient mailbox has the "
                "letter.", "Check this ID later for a read or linked reply. Keep the same letter.")
    if reason == "wake_verdict_unverified":
        return ("xdev could not verify how the addressed chat was reached, so a wake is unconfirmed "
                "(wake_verdict_unverified). The recipient mailbox has the letter.",
                "Check this ID later for a read or linked reply. Keep the same letter.")
    if reason == "wake_cause_unrecorded":
        return (f"The receiving xdev recorded a reminder ({outcome.get('wake_route')} at {_when(outcome)}) without "
                "recording what caused it (an older ledger row), so a realtime wake is unconfirmed.",
                "Check this ID later for a read or linked reply. Keep the same letter.")
    if reason == "pipe_notice_unverified":
        waited = outcome.get("waited_seconds")
        stale = (f" The chat had still not read the letter {waited} s later." if isinstance(waited, int)
                 and waited > TAKE_UP_SECONDS else "")
        return ("xdev's native pipe route wrote the fixed new-mail note to the addressed chat "
                f"(at {_when(outcome)}), but its arrival in the chat's transcript is not confirmed yet; the file-hook "
                "reminder was not repeated (at most once)." + stale,
                "Check this ID later for a read or linked reply. If the chat restarts, its next start reminds it again.")
    if reason == "reminded_on_next_start":
        # refute3 O2: SessionStart also fires when an open chat compacts or clears its context (/compact, /clear).
        return ("The addressed chat was not woken in real time; it was reminded at its next session start (when the "
                "chat started, resumed, or had its context compacted or cleared; "
                f"{outcome.get('wake_route')} at {_when(outcome)}) and has not read the letter yet.",
                "Check this ID later for a read or linked reply. Keep the same letter.")
    if reason == "hook_signal_written" and listener in ("watch_lost_after_cd", "watch_unconfirmed"):
        return (f"A file-hook signal was written; the chat's file watch is not confirmed ({listener}). The recipient "
                "mailbox has the letter and the reminder is also recorded for the chat's next start.",
                SIGNAL_NEXT[listener])
    return None


def _cmd(args):
    from src.runtime.messages import quote_cli_arg
    return "xdev " + " ".join(str(a) if str(a).startswith("<") and str(a).endswith(">") else quote_cli_arg(str(a))
                              for a in args)


def claude_alternatives(session, identifier, *, claude_home=None, status_args=None, hook=None, wait_hook=None,
                        hook_said=False):
    """R06 (D124 item 5): workable ways to reach a Claude chat that this letter has not reached now, besides
    activating the chat in Claude Desktop. Returns (alternatives, text); argument lists only, never a shell string.

    hook: 'set_up' when xdev's file hook is known to be set up for the chat's profile (this send set it up, or the
    profile is enrolled on this device), else None (unknown or not set up). wait_hook: armed / installed /
    not_installed / None. hook_said: the caller's text already says the hook is set up. Only the address's own
    profile (claude_home) is named; a profile path discovered on this device is never shown."""
    profile = claude_home or "<claude-config-dir>"
    enable = ["ai", "--enable-claude-hook", "--claude-home", profile]
    as_profile = ["--as-profile", claude_home] if claude_home else []
    inbox = ["msg", "inbox", "--as-client", "claude", "--as-session", session, *as_profile, "--unread-only"]
    read = ["msg", "read", identifier, "--as-client", "claude", "--as-session", session, *as_profile]
    status = list(status_args) if status_args else ["msg", "status", identifier]
    alternatives, parts = [], []
    if hook == "set_up":
        alternatives.append({"option": "file_hook_set_up", "takes_effect": "next_start_or_resume"})
        if not hook_said:
            parts.append("xdev's verified file hook is set up for this chat's Claude profile; it takes effect when the "
                         "chat next starts or is resumed, and that start reminds the chat of this letter.")
    else:
        alternatives.append({"option": "enable_file_hook", "run_on": "receiving_device", "args": enable,
                             "takes_effect": "next_start_or_resume"})
        parts.append(f"On the receiving device, run {_cmd(enable)} to enable xdev's verified file hook for the chat's "
                     "Claude profile (if it is not set up yet); it takes effect when the chat next starts or is "
                     "resumed, and that start reminds the chat of this letter.")
    if wait_hook not in ("armed", "installed"):
        wait = enable + ["--claude-wait-hook", "on"]
        alternatives.append({"option": "enable_wait_hook", "run_on": "receiving_device", "args": wait,
                             "takes_effect": "next_start_or_resume"})
        parts.append(f"{_cmd(wait)} also turns on the resident wait hook (from the chat's next start), which reminds "
                     "an idle chat even when its file watch is lost.")
    alternatives.append({"option": "chat_reads_mailbox", "run_by": "addressed_chat_or_its_user", "args": inbox,
                         "then_args": read})
    parts.append(f"Ask the chat, or its user, to read its mailbox: {_cmd(inbox)}, then {_cmd(read)}.")
    alternatives.append({"option": "keep_checking_same_id", "args": status})
    parts.append(f"The letter stays in the recipient mailbox; keep checking this ID with {_cmd(status)} instead of "
                 "resending.")
    alternatives.append({"option": "resume_in_claude_desktop"})
    return alternatives, "Other ways to reach this chat besides activating it in Claude Desktop: " + " ".join(parts)


# ---------------------------------------------------------------- learning (existing recipe API)

def learn(root, session, scope, rows, route, instance):
    """A real-time reminder delivered by the wait hook or FileChanged is verified file-hook evidence."""
    if route not in LEARNING_ROUTES or not rows:
        return []
    from src.adapters import claude, claude_file_hook, recipes
    states = []
    for _, message_id, policy in rows:
        if not isinstance(message_id, str) or message_id.startswith(claude_file_hook.WAKE_NOTICE_PREFIX):
            continue
        try:
            decision = recipes.record(
                root, "claude", session, scope=scope, baseline=claude.BASELINE_RECIPE,
                observed=claude.FILE_HOOK_RECIPE, accepted=True, instance=instance or None, message_id=message_id,
                policy=policy if policy in ("candidate", "temporary", "permanent") else "candidate")
            states.append(decision.get("state"))
        except Exception:
            continue
    return states
