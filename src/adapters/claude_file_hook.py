"""Public Claude Code SessionStart/FileChanged hooks integrated with --client claude."""
import argparse
from contextlib import closing, nullcontext, redirect_stderr
from functools import wraps
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
import tempfile
import time
from uuid import UUID, uuid4

_RUNTIME_ROOT = str(Path(__file__).resolve().parents[2])
if _RUNTIME_ROOT not in sys.path:
    sys.path.insert(0, _RUNTIME_ROOT)


FILE_HOOK_RECIPE = "documented-file-hook-v1"
HOOK_MARKER = "--claude-file-hook-dispatch"
# P1: every event an xdev hook item may be written under (enable adds, disable removes, detection scans).
HOOK_EVENTS = ("SessionStart", "FileChanged", "CwdChanged", "Stop")
WAIT_HOOK_TIMEOUT = 86400
RE_REMIND_MAX_COUNT = 3
RE_REMIND_WINDOW_SECONDS = 24 * 60 * 60
# B (D89): AD7 wake-failure callbacks (wake_recovery._emit_local_wake_receipt) get at most one reminder each.
WAKE_NOTICE_PREFIX = "xdev-wake-notice-"
WAKE_NOTICE_LINES_MAX = 3
ANNOUNCING_CLAIM_TTL = 10.0
SYNC_HOOK_BUDGET_SECONDS = 2.0
ASYNC_MAINT_WINDOW_SECONDS = 2.5
ASYNC_HARD_DEADLINE_SECONDS = 3.0
ORPHAN_PULSE_MIN_AGE_SECONDS = 3600.0
ORPHAN_PULSE_MAX_DELETE_PER_ROUND = 200
PENDING_REG_MAX_BYTES = 4096
PENDING_REG_TTL_SECONDS = 24 * 60 * 60
HOOK_DIAG_MAX_BYTES = 16384
HOOK_DIAG_KEEP_BYTES = 8192
_PENDING_REG_NAME_RE = re.compile(r"^pending-reg-([0-9a-f]{16}|[0-9a-f]{64})(?:-([0-9a-f]{6,32}))?\.json$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ORPHAN_SWEEP_BEFORE_LOCK_HOOK = None

# Inline ASCII launcher so missing install roots or missing entry.py never trigger Python's default exit code 2.
_INLINE_GUARD = (
    "import pathlib,runpy,sys;c=0\n"
    "try:\n"
    " p=pathlib.Path(sys.argv[1]);sys.argv=sys.argv[1:]\n"
    " if p.is_file():runpy.run_path(str(p),run_name='__main__')\n"
    "except SystemExit as e:\n"
    " c=2 if e.code==2 else 0\n"
    "except BaseException:\n"
    " c=0\n"
    "raise SystemExit(c)"
)

_ENTRY_TEMPLATE = '''"""Stable Claude hook trampoline surviving xdev upgrades and 1.1.4 rollbacks."""
from pathlib import Path
import re
import runpy
import sys

root = Path(__file__).resolve().parents[2]
target = None
pointer = root / "current.txt"
if pointer.is_file():
    try:
        ver = pointer.read_text(encoding="ascii").splitlines()[0].strip()
    except (OSError, UnicodeError, IndexError):
        raise SystemExit(0)
    if not re.fullmatch(r"[0-9a-f]{64}", ver):
        raise SystemExit(0)
    candidate = root / "releases" / ver / "src" / "adapters" / "claude_file_hook.py"
    if candidate.is_file():
        target = candidate
else:
    fallback_path = __FALLBACK_SOURCE__
    if fallback_path:
        candidate = Path(fallback_path)
        if candidate.is_file():
            target = candidate

if target is None:
    raise SystemExit(0)

runtime_root = str(target.resolve().parents[2])
if runtime_root not in sys.path:
    sys.path.insert(0, runtime_root)
runpy.run_path(str(target), run_name="__main__")
'''


class _HookParser(argparse.ArgumentParser):
    """Never emit exit code 2 or stderr usage when invoked by a Claude hook."""

    def error(self, message):
        raise SystemExit(0)

    def exit(self, status=0, message=None):
        raise SystemExit(0)


def _optional(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (KeyError, TypeError, ValueError, OSError, sqlite3.Error):
            return None
    return wrapper


def _norm_profile(raw):
    from src.adapters import claude_profile
    path = claude_profile._local_path(str(raw))
    resolved = path.resolve()
    return resolved, os.path.normcase(str(resolved))


def _state_dir(root):
    from src.adapters import claude_profile
    return claude_profile._local_path(str(Path(root) / "state" / "claude-file-hook"))


def _entry_script_path(root):
    return _state_dir(root) / "entry.py"


def _ensure_entry_script(root):
    entry = _entry_script_path(root)
    entry.parent.mkdir(parents=True, exist_ok=True)
    fallback = None if (Path(root) / "current.txt").is_file() else str(Path(__file__).resolve())
    content = _ENTRY_TEMPLATE.replace("__FALLBACK_SOURCE__", repr(fallback))
    fd, temp_name = tempfile.mkstemp(dir=str(entry.parent), prefix=".xdev-hook-entry-", suffix=".tmp")
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(temp_path, entry)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return entry


def _pulse_key(norm_home, session):
    return hashlib.sha256(json.dumps([norm_home, session], separators=(",", ":")).encode("utf-8")).hexdigest()


def _dir_is_missing(raw_path):
    """Return True only when os.stat confirms the directory is absent (never on transient PermissionError)."""
    try:
        st = os.stat(raw_path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return not stat.S_ISDIR(st.st_mode)


def _engine_state(pid, birth):
    """Classify registered engine liveness; empty pid/birth is unattested, never exited."""
    if pid is None or not birth:
        return "unattested"
    from src.adapters import claude_profile
    return "live" if claude_profile._live_host({"engine_pid": pid, "engine_start": birth}) else "exited"


def _r75_instance_token(session, pid, birth):
    """v1.3-C1: slot-independent (session, pid, birth) token so live engines across R7-4 moves share one token."""
    return hashlib.sha256(f"{session}:{pid}:{birth}".encode("utf-8")).hexdigest()


def _fs_path(raw):
    """Return extended-length \\\\?\\ path on Windows when approaching MAX_PATH (LongPathsEnabled=0)."""
    p_str = os.fspath(raw)
    if os.name != "nt" or p_str.startswith("\\\\?\\"):
        return p_str
    abs_str = os.path.abspath(p_str)
    if len(abs_str) < 140:
        return abs_str
    if abs_str.startswith("\\\\"):
        return "\\\\?\\UNC\\" + abs_str[2:]
    return "\\\\?\\" + abs_str


def _ensure_pulse_with_utime(pulse_path):
    """v1.3-C4: post-commit ensure .pulse exists on disk and refresh mtime via os.utime.

    R06 (F2): this touch is not a letter's signal (SessionStart, also on /compact and /clear, or a registration), but a
    watching engine still fires FileChanged for it; its time is recorded first (.touch.json) so a claim it causes is
    not taken for the arrival of a letter that came before it."""
    try:
        os.makedirs(_fs_path(pulse_path.parent), exist_ok=True)
        name = Path(pulse_path).name
        if name.endswith(".pulse"):
            from src.adapters import claude_hook_state
            claude_hook_state._write_json(Path(pulse_path).parent / (name[:-6] + ".touch.json"),
                                          {"v": 1, "at": time.time(), "event": "SessionStart"})
        fp = _fs_path(pulse_path)
        if os.path.lexists(fp):
            info = os.lstat(fp)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400:
                return False
        else:
            with open(fp, "ab"):
                pass
        now_ts = time.time()
        os.utime(fp, (now_ts, now_ts))
        return True
    except OSError:
        return False


def _ensure_columns(conn, table, specs):
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for col_name, ddl in specs:
        if col_name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {ddl}")


def _profile_db(root, *, write=False, timeout=5.0):
    directory = _state_dir(root)
    path = directory / "profiles.sqlite3"
    for candidate in (path, *(path.with_name(path.name + s) for s in ("-journal", "-wal", "-shm"))):
        try:
            info = os.lstat(_fs_path(candidate))
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Claude hook profile store requires ordinary private files")
    if not write and not os.path.isfile(_fs_path(path)):
        return None
    if write:
        os.makedirs(_fs_path(directory), exist_ok=True)
    mode = "rwc" if write else "ro"
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=timeout)
    if write:
        try:
            with conn:
                conn.execute("CREATE TABLE IF NOT EXISTS profile_namespace "
                             "(id INTEGER PRIMARY KEY CHECK(id=1), salt BLOB NOT NULL)")
                conn.execute("INSERT OR IGNORE INTO profile_namespace VALUES (1, ?)", (secrets.token_bytes(32),))
                conn.execute("CREATE TABLE IF NOT EXISTS opted_profiles ("
                             "norm_home TEXT PRIMARY KEY, raw_home TEXT NOT NULL, scope TEXT NOT NULL, "
                             "enabled INTEGER NOT NULL, updated_at REAL NOT NULL, "
                             "migrated_from TEXT, migrated_to TEXT, "
                             "created_settings INTEGER NOT NULL DEFAULT 0, style_meta TEXT, "
                             "migration_kind TEXT, migration_target TEXT, migration_stamp REAL)")
                _ensure_columns(conn, "opted_profiles", (
                    ("migrated_from", "TEXT"),
                    ("migrated_to", "TEXT"),
                    ("created_settings", "INTEGER NOT NULL DEFAULT 0"),
                    ("style_meta", "TEXT"),
                    ("migration_kind", "TEXT"),
                    ("migration_target", "TEXT"),
                    ("migration_stamp", "REAL"),
                ))
                conn.execute("CREATE TABLE IF NOT EXISTS registrations ("
                             "session TEXT NOT NULL, norm_home TEXT NOT NULL, pulse_key TEXT NOT NULL, "
                             "pid INTEGER, birth TEXT, updated_at REAL NOT NULL, "
                             "PRIMARY KEY(session, norm_home))")
        except BaseException:
            conn.close()
            raise
    return conn


def _begin_immediate_mailbox_deadline(conn, deadline):
    """Acquire BEGIN IMMEDIATE on messages.sqlite3 using <=150ms PRAGMA busy_timeout slices (zero progress_handler)."""
    while True:
        rem = deadline - time.monotonic()
        ms = max(1, min(150, int(rem * 500)))
        conn.execute(f"PRAGMA busy_timeout = {ms}")
        t0 = time.monotonic()
        try:
            conn.execute("BEGIN IMMEDIATE")
            post_ms = max(50, min(400, int(max(0.05, deadline - time.monotonic()) * 1000)))
            conn.execute(f"PRAGMA busy_timeout = {post_ms}")
            return
        except sqlite3.OperationalError as err:
            if (getattr(err, "sqlite_errorcode", 0) & 255) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            rem2 = deadline - time.monotonic()
            if rem2 <= 0:
                raise
            if (time.monotonic() - t0) < 0.005:
                time.sleep(min(0.01, rem2))


def _mailbox_db(root, *, write=True, timeout=2.0, deadline=None):
    path = Path(root) / "state" / "messages.sqlite3"
    if not write and not path.is_file():
        return None
    mode = "rw" if write else "ro"
    eff_timeout = 0.0 if deadline is not None else timeout
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=eff_timeout)
    if write:
        try:
            if deadline is not None:
                _begin_immediate_mailbox_deadline(conn, deadline)
            with (nullcontext(conn) if deadline is not None else conn):
                conn.execute("CREATE TABLE IF NOT EXISTS claude_file_hook_notices ("
                             "slot TEXT NOT NULL, seq INTEGER NOT NULL, message_id TEXT NOT NULL, "
                             "session TEXT NOT NULL, norm_home TEXT NOT NULL, scope TEXT NOT NULL, "
                             "recipe_policy TEXT NOT NULL DEFAULT 'automatic', "
                             "announced INTEGER NOT NULL DEFAULT 0, consumed INTEGER NOT NULL DEFAULT 0, "
                             "pinned_home INTEGER NOT NULL DEFAULT 0, "
                             "last_announced_instance TEXT, announce_count INTEGER NOT NULL DEFAULT 0, "
                             "unattested_tokens TEXT, announcing_token TEXT, announcing_at REAL, "
                             "PRIMARY KEY(slot, seq))")
                _ensure_columns(conn, "claude_file_hook_notices", (
                    ("pinned_home", "INTEGER NOT NULL DEFAULT 0"),
                    ("last_announced_instance", "TEXT"),
                    ("announce_count", "INTEGER NOT NULL DEFAULT 0"),
                    ("unattested_tokens", "TEXT"),
                    ("announcing_token", "TEXT"),
                    ("announcing_at", "REAL"),
                ))
                conn.execute("UPDATE claude_file_hook_notices SET announce_count = 1 WHERE announced = 1 AND announce_count = 0")
        except BaseException:
            try:
                if conn.in_transaction:
                    conn.rollback()
            except sqlite3.Error:
                pass
            conn.close()
            raise
    return conn


def _compute_scope(salt, raw_home):
    default_home = os.path.normcase(str((Path.home() / ".claude").resolve()))
    if os.path.normcase(str(Path(raw_home).resolve())) == default_home:
        return "local-default"
    return "profile-" + hmac.digest(salt, os.fsencode(os.path.normcase(str(Path(raw_home).resolve()))), "sha256").hex()[:24]


def _is_our_hook_item(item):
    return isinstance(item, dict) and isinstance(item.get("args"), list) and HOOK_MARKER in item["args"]


def _is_our_hook_group(group):
    if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
        return False
    return any(_is_our_hook_item(h) for h in group["hooks"])


def hook_entries(root, profile, *, entry_script=None, wait_hook=False):
    resolved_root = Path(root).resolve()
    resolved_profile, _ = _norm_profile(profile)
    runner = str((entry_script or _entry_script_path(resolved_root)).resolve())
    base_args = ["-I", "-B", "-c", _INLINE_GUARD, runner, HOOK_MARKER,
                 "--root", str(resolved_root), "--profile", str(resolved_profile)]
    sync_watch = {"type": "command", "command": sys.executable, "args": base_args, "timeout": 5}
    backlog_rewake = {"type": "command", "command": sys.executable,
                      "args": [*base_args, "--check-backlog"], "timeout": 5, "asyncRewake": True}
    file_rewake = {"type": "command", "command": sys.executable,
                   "args": base_args, "timeout": 5, "asyncRewake": True}
    # P1 (A, A+): the engine replaces its dynamic watch list with what CwdChanged hooks return, so a synchronous
    # CwdChanged hook hands the same .pulse back after every persistent cd; no matcher is ever written.
    entries = {
        "SessionStart": {"hooks": [sync_watch, backlog_rewake]},
        "FileChanged": {"hooks": [file_rewake]},
        "CwdChanged": {"hooks": [dict(sync_watch), dict(backlog_rewake)]},
    }
    if wait_hook:
        # P1 (C): resident wait hook, re-armed after every turn; off unless requested (see claude_wake_waiter).
        waiter = {"type": "command", "command": sys.executable, "args": [*base_args, "--wait-mail"],
                  "timeout": WAIT_HOOK_TIMEOUT, "asyncRewake": True}
        entries["SessionStart"]["hooks"].append(waiter)
        entries["Stop"] = {"hooks": [dict(waiter)]}
    return entries


def _detect_json_style(raw_bytes, existing_obj):
    """Capture non-sensitive formatting tokens only; never store user keys or values."""
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    body = raw_bytes[3:] if has_bom else raw_bytes
    has_crlf = b"\r\n" in body
    text = raw_bytes.decode("utf-8-sig")
    trailing_nl = raw_bytes.endswith(b"\n")
    stripped = text.strip()
    if "\n" not in stripped and stripped not in ("{}", ""):
        indent = None
        item_sep = ", " if ", " in stripped else ","
        kv_sep = ": " if ": " in stripped else ":"
    else:
        match = re.search(r"\r?\n([ \t]+)\"", text)
        indent = match.group(1) if match else "  "
        item_sep, kv_sep = ",", ": "
    has_non_ascii = any(b >= 0x80 for b in body)
    has_u_escape = bool(re.search(r"\\u[0-9a-fA-F]{4}", text))
    ensure_ascii = bool(has_u_escape and not has_non_ascii)
    hooks_val = existing_obj.get("hooks") if isinstance(existing_obj, dict) else None
    had_hooks = isinstance(existing_obj, dict) and "hooks" in existing_obj
    had_events = [ev for ev in HOOK_EVENTS
                  if isinstance(hooks_val, dict) and ev in hooks_val]
    return {
        "bom": has_bom,
        "crlf": has_crlf,
        "trailing_nl": trailing_nl,
        "indent": indent,
        "sep": [item_sep, kv_sep],
        "ascii": ensure_ascii,
        "had_hooks": had_hooks,
        "had_events": had_events,
    }


def _default_json_style():
    return {
        "bom": False,
        "crlf": False,
        "trailing_nl": True,
        "indent": "  ",
        "sep": [",", ": "],
        "ascii": False,
        "had_hooks": False,
        "had_events": [],
    }


def _atomic_write_json_styled(target, data, style=None):
    fmt = style or _default_json_style()
    indent = fmt.get("indent", "  ")
    sep = tuple(fmt.get("sep") or (",", ": "))
    dumped = json.dumps(data, ensure_ascii=bool(fmt.get("ascii", False)), indent=indent, separators=sep)
    nl = "\r\n" if fmt.get("crlf") else "\n"
    if nl != "\n":
        dumped = dumped.replace("\n", nl)
    if fmt.get("trailing_nl", True):
        dumped += nl
    raw_out = (b"\xef\xbb\xbf" if fmt.get("bom") else b"") + dumped.encode("utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".xdev-claude-settings-", suffix=".tmp")
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw_out)
        os.replace(temp_path, target)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def _strip_our_items_from_groups(current_list):
    filtered = []
    removed_any = False
    for group in current_list:
        if isinstance(group, dict) and isinstance(group.get("hooks"), list):
            orig_hooks = group["hooks"]
            kept = [h for h in orig_hooks if not _is_our_hook_item(h)]
            if len(kept) != len(orig_hooks):
                removed_any = True
                if kept:
                    filtered.append({**group, "hooks": kept})
            else:
                filtered.append(group)
        else:
            filtered.append(group)
    return filtered, removed_any


def configure_profile(root, profile, *, enable=True, wait_hook=None, set_inbound=True):
    """One-time local operator enrollment/removal for a physical Claude profile directory.

    wait_hook: True/False installs/omits the resident wait hook (SessionStart + Stop); None keeps what the
    profile's settings already have (off for a new enrollment).
    set_inbound: False leaves crossSessionInbound untouched on enable (P3: the install-level enroller keeps a
    user's own explicit hold/refuse) and on removal (review.11 B2: an undo puts back only a value xdev wrote).
    """
    resolved_profile, norm_home = _norm_profile(profile)
    from src.adapters import claude_inbound_policy
    inbound = None
    if not enable and set_inbound:
        # P2 (4b): put the profile's own crossSessionInbound back first, so the hooks removal below ends with the
        # file exactly as it was before enrollment.
        try:
            inbound = claude_inbound_policy.restore(root, resolved_profile, norm_home)
        except (OSError, ValueError, sqlite3.Error):
            inbound = {"setting": claude_inbound_policy.SETTING, "status": "restore_unverified", "changed": False}
    settings_path = resolved_profile / "settings.json"
    existed_on_disk = settings_path.exists()
    raw_bytes = b""
    if existed_on_disk:
        info = settings_path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Claude settings.json must be an ordinary local file")
        raw_bytes = settings_path.read_bytes()
        existing = json.loads(raw_bytes.decode("utf-8-sig") or "{}")
        if not isinstance(existing, dict):
            raise ValueError("Claude settings.json must contain a JSON object")
    else:
        existing = {}

    hooks_in = existing.get("hooks")
    if hooks_in is None:
        hooks_obj = {}
    elif not isinstance(hooks_in, dict):
        raise ValueError("Claude settings.json hooks field must be an object")
    else:
        hooks_obj = dict(hooks_in)
    for ev_name in HOOK_EVENTS:
        if ev_name in hooks_obj and not isinstance(hooks_obj[ev_name], list):
            raise ValueError("Claude hook event configuration must be a list")
    if wait_hook is None:
        from src.adapters import claude_hook_state
        wait_hook = bool(enable and existed_on_disk and claude_hook_state.wait_hook_installed(resolved_profile))

    prior_scope = None
    prior_enabled = 0
    prior_created = 0
    prior_style = None
    with closing(_profile_db(root, write=True)) as db, db:
        cols = {r[1] for r in db.execute("PRAGMA table_info(opted_profiles)").fetchall()}
        if "created_settings" in cols and "style_meta" in cols:
            row = db.execute(
                "SELECT scope, enabled, created_settings, style_meta FROM opted_profiles WHERE norm_home=?",
                (norm_home,),
            ).fetchone()
            if row:
                prior_scope, prior_enabled, prior_created, raw_meta = row
                if raw_meta:
                    try:
                        prior_style = json.loads(raw_meta)
                    except ValueError:
                        prior_style = None

    detected_style = _detect_json_style(raw_bytes, existing) if existed_on_disk else _default_json_style()
    if enable:
        if not resolved_profile.exists():
            resolved_profile.mkdir(parents=True, exist_ok=True)
        entry_script = _ensure_entry_script(root)
        active_style = prior_style if (prior_enabled and prior_style) else detected_style
        created_flag = prior_created if prior_enabled else (0 if existed_on_disk else 1)
    else:
        entry_script = _entry_script_path(root)
        active_style = dict(detected_style)
        if prior_style:
            active_style["had_hooks"] = bool(prior_style.get("had_hooks", False))
            active_style["had_events"] = list(prior_style.get("had_events") or [])
            if existing == {} or set(existing.keys()) <= {"hooks"}:
                active_style["indent"] = prior_style.get("indent", active_style["indent"])
                active_style["sep"] = prior_style.get("sep", active_style["sep"])
        else:
            active_style["had_events"] = []
            if set((existing.get("hooks") or {}).keys()) <= set(HOOK_EVENTS):
                active_style["had_hooks"] = False
        created_flag = prior_created

    desired = hook_entries(root, resolved_profile, entry_script=entry_script, wait_hook=bool(enable and wait_hook))
    removed_any = False
    had_events = set(active_style.get("had_events") or [])
    for event_name in HOOK_EVENTS:
        group_entry = desired.get(event_name)
        if group_entry is None and event_name not in hooks_obj:
            continue
        current_list = hooks_obj.get(event_name, [])
        filtered, removed = _strip_our_items_from_groups(current_list)
        removed_any = removed_any or removed
        if group_entry is None and not removed:
            continue  # no xdev item there before or now: leave the user's list exactly as it was
        if enable and group_entry is not None:
            filtered.append(group_entry)
        if filtered or ((not enable or group_entry is None) and event_name in had_events):
            hooks_obj[event_name] = filtered
        else:
            hooks_obj.pop(event_name, None)

    updated = dict(existing)
    if hooks_obj or (not enable and active_style.get("had_hooks")):
        updated["hooks"] = hooks_obj
    else:
        updated.pop("hooks", None)

    if enable:
        _atomic_write_json_styled(settings_path, updated, active_style)
        # P2 (4b): graded inbound, under the installation's consent: record the previous value, set accept for
        # xdev's fixed-format notes only (no other key touched); an organization hold is recorded, not fought.
        try:
            inbound = (claude_inbound_policy.enroll(root, resolved_profile, norm_home) if set_inbound else
                       {"setting": claude_inbound_policy.SETTING, "status": "not_requested", "changed": False})
        except (OSError, ValueError, sqlite3.Error):
            inbound = {"setting": claude_inbound_policy.SETTING, "status": "enroll_unverified", "changed": False}
    elif existed_on_disk:
        if created_flag and not updated:
            settings_path.unlink(missing_ok=True)
        elif removed_any or prior_enabled:
            _atomic_write_json_styled(settings_path, updated, active_style)

    now = time.time()
    style_blob = json.dumps(active_style, separators=(",", ":")) if enable else None
    continuations = []
    reg_sessions = set()
    with closing(_profile_db(root, write=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        salt = db.execute("SELECT salt FROM profile_namespace WHERE id=1").fetchone()[0]
        scope = _compute_scope(salt, resolved_profile) if enable else (prior_scope or _compute_scope(salt, resolved_profile))
        if not enable:
            # I1 + I2 (N1') + Decision 6.2: cascade revocation along migrated_from and permanently clear all 3 migration columns.
            todo, seen = [norm_home], {norm_home}
            while todo:
                for child, child_raw, child_on in db.execute(
                    "SELECT norm_home, raw_home, enabled FROM opted_profiles WHERE migrated_from=?",
                    (todo.pop(),),
                ).fetchall():
                    if child not in seen:
                        seen.add(child)
                        todo.append(child)
                        db.execute(
                            "UPDATE opted_profiles SET enabled=0, migrated_to=NULL, migration_kind=NULL, "
                            "migration_target=NULL, migration_stamp=NULL, updated_at=? WHERE norm_home=?",
                            (now, child),
                        )
                        db.execute("UPDATE registrations SET pid=NULL, birth=NULL WHERE norm_home=?", (child,))
                        if child_on:
                            continuations.append(child_raw)
        db.execute(
            "INSERT INTO opted_profiles("
            "norm_home, raw_home, scope, enabled, updated_at, migrated_from, migrated_to, "
            "created_settings, style_meta, migration_kind, migration_target, migration_stamp"
            ") VALUES (?,?,?,?,?,NULL,NULL,?,?,NULL,NULL,NULL) "
            "ON CONFLICT(norm_home) DO UPDATE SET raw_home=excluded.raw_home, scope=excluded.scope, "
            "enabled=excluded.enabled, updated_at=excluded.updated_at, "
            "migrated_from=CASE WHEN excluded.enabled=1 THEN NULL ELSE opted_profiles.migrated_from END, "
            "migrated_to=NULL, migration_kind=NULL, migration_target=NULL, migration_stamp=NULL, "
            "created_settings=excluded.created_settings, style_meta=excluded.style_meta",
            (norm_home, str(resolved_profile), scope, 1 if enable else 0, now,
             created_flag if enable else 0, style_blob),
        )
        if not enable:
            db.execute("UPDATE registrations SET pid=NULL, birth=NULL WHERE norm_home=?", (norm_home,))
        else:
            reg_sessions = {r[0] for r in db.execute("SELECT session FROM registrations WHERE norm_home=?", (norm_home,)).fetchall()}
    if enable:
        try:
            from src.runtime import wake_recovery, wake_worker
            if wake_recovery.rearm_static(root, client="claude", profile=str(resolved_profile),
                                          session_set=reg_sessions, timeout=0.25, trigger_worker=False):
                wake_worker.dispatch_rearm_detached(root)
        except Exception:
            pass
    return {
        "ok": True,
        "client": "claude",
        "backend": "documented_file_changed_hook",
        "recipe": FILE_HOOK_RECIPE,
        "status": "profile_hook_enabled" if enable else "profile_hook_disabled",
        "scope": scope,
        "automatic_session_registration": bool(enable),
        "hook_events": sorted(desired) if enable else [],
        "cwd_watch_resupply": bool(enable),
        "wait_hook": "enabled" if enable and wait_hook else "disabled",
        "inbound_policy": inbound,
        **({} if enable else {"continuations_disabled": continuations}),
    }


def _ApplicableEnvVars(session=None):
    # P9 tightened: file-hook lookup honors only explicit --claude-home or XDEV_CLAUDE_HOME,
    # never the caller/sender process's own CLAUDE_CONFIG_DIR.
    return ("XDEV_CLAUDE_HOME",)


def _is_confirmed_move_hop(hop_raw, hop_enabled, hop_kind, hop_target, hop_stamp, hop_updated_at, expected_to):
    """Decision 6.1 + m5: strict fail-closed single hop check (NULL kind, mismatched target or stamp never qualifies)."""
    return (
        not hop_enabled
        and hop_kind == "moved_on_vanish"
        and hop_target == expected_to
        and hop_stamp is not None
        and hop_updated_at is not None
        and float(hop_stamp) == float(hop_updated_at)
        and _dir_is_missing(hop_raw)
    )


def _opted_has_strict_cols(pdb):
    cols = {r[1] for r in pdb.execute("PRAGMA table_info(opted_profiles)").fetchall()}
    return {"migrated_to", "migration_kind", "migration_target", "migration_stamp"} <= cols, "migrated_to" in cols


def _confirmed_move_ancestors_in_db(pdb, active_norm):
    has_strict, _ = _opted_has_strict_cols(pdb)
    if not has_strict:
        return set()
    all_rows = pdb.execute(
        "SELECT norm_home, raw_home, enabled, migrated_to, migration_kind, migration_target, migration_stamp, updated_at "
        "FROM opted_profiles"
    ).fetchall()
    by_mig_to = {}
    active_enabled = False
    for h_norm, h_raw, h_en, h_to, h_kind, h_target, h_stamp, h_upd in all_rows:
        if h_norm == active_norm and h_en:
            active_enabled = True
        if h_to:
            by_mig_to.setdefault(h_to, []).append((h_norm, h_raw, h_en, h_kind, h_target, h_stamp, h_upd))
    if not active_enabled:
        return set()
    ancestors = set()
    frontier = [active_norm]
    seen = {active_norm}
    while frontier:
        target = frontier.pop(0)
        for h_norm, h_raw, h_en, h_kind, h_target, h_stamp, h_upd in by_mig_to.get(target, ()):
            if h_norm in seen:
                continue
            if _is_confirmed_move_hop(h_raw, h_en, h_kind, h_target, h_stamp, h_upd, target):
                seen.add(h_norm)
                ancestors.add(h_norm)
                frontier.append(h_norm)
    return ancestors


def confirmed_move_ancestors(root, active_norm):
    pdb = _profile_db(root, write=False)
    if pdb is None:
        return set()
    try:
        with closing(pdb):
            return _confirmed_move_ancestors_in_db(pdb, active_norm)
    except (OSError, ValueError, sqlite3.Error):
        return set()


def _resolve_active_tail_in_db(pdb, start_norm, *, has_strict=None):
    """Decision 6.3 (F1 修法乙): walk R7-4 moved_on_vanish forward chain from start_norm to active tail slot T."""
    if has_strict is None:
        has_strict, _ = _opted_has_strict_cols(pdb)
    sel = (
        "SELECT raw_home, scope, enabled, migrated_to, migration_kind, migration_target, migration_stamp, updated_at "
        "FROM opted_profiles WHERE norm_home=?"
        if has_strict else
        "SELECT raw_home, scope, enabled, NULL, NULL, NULL, NULL, updated_at FROM opted_profiles WHERE norm_home=?"
    )
    row = pdb.execute(sel, (start_norm,)).fetchone()
    if row is None:
        return None
    raw_home, scope, enabled, mig_to, mig_kind, mig_target, mig_stamp, upd_at = row
    if enabled:
        return (start_norm, raw_home, scope, False)
    if not has_strict:
        return None
    cur_raw, cur_en, cur_to, cur_kind, cur_target, cur_stamp, cur_upd = (
        raw_home, enabled, mig_to, mig_kind, mig_target, mig_stamp, upd_at
    )
    seen = {start_norm}
    while not cur_en and cur_to and cur_to not in seen:
        if not _is_confirmed_move_hop(cur_raw, cur_en, cur_kind, cur_target, cur_stamp, cur_upd, cur_to):
            return None
        seen.add(cur_to)
        nxt = pdb.execute(sel, (cur_to,)).fetchone()
        if nxt is None:
            return None
        if nxt[2]:
            return (cur_to, nxt[0], nxt[1], True)
        cur_raw, _, cur_en, cur_to, cur_kind, cur_target, cur_stamp, cur_upd = nxt
    return None


def _unlink_unreferenced_pulses(root, wdb, candidate_pulse_keys):
    if not candidate_pulse_keys:
        return []
    pending_pks = _valid_pending_reg_pulse_keys(root)
    to_remove = []
    for pk in set(candidate_pulse_keys):
        if not pk or pk in pending_pks:
            continue
        if not wdb.execute("SELECT 1 FROM registrations WHERE pulse_key=? LIMIT 1", (pk,)).fetchone():
            to_remove.append(pk)
    return to_remove


def _remove_pulse_files(root, pulse_keys):
    from src.adapters import claude_hook_state
    sdir = _state_dir(root)
    for pk in pulse_keys:
        claude_hook_state.remove_sidecars(root, pk)
        try:
            fp = _fs_path(sdir / (pk + ".pulse"))
            info = os.lstat(fp)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not (getattr(info, "st_file_attributes", 0) & 0x400):
                try:
                    os.unlink(fp)
                except FileNotFoundError:
                    pass
        except OSError:
            pass


def _pending_reg_files(root):
    sdir = _state_dir(root)
    sdir_fs = _fs_path(sdir)
    if not os.path.isdir(sdir_fs):
        return []
    found = []
    try:
        with os.scandir(sdir_fs) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError:
        return []
    for entry in entries:
        if not _PENDING_REG_NAME_RE.fullmatch(entry.name):
            continue
        try:
            info = os.lstat(entry.path)
            if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and not (getattr(info, "st_file_attributes", 0) & 0x400)
                    and 0 < info.st_size <= PENDING_REG_MAX_BYTES):
                found.append(sdir / entry.name)
        except OSError:
            continue
    return found


def _parse_and_validate_pending_reg(pfile, *, now=None):
    """v1.3-C3 (2): validate file structure, canonical UUID, pulse_key match, transcript under <actual>/projects, <=24h."""
    now_ts = time.time() if now is None else now
    m = _PENDING_REG_NAME_RE.fullmatch(pfile.name)
    if not m:
        return None
    name_pk = m.group(1)
    try:
        with open(_fs_path(pfile), "rb") as fh:
            raw_bytes = fh.read(PENDING_REG_MAX_BYTES + 1)
        if not (0 < len(raw_bytes) <= PENDING_REG_MAX_BYTES):
            return None
        rec = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(rec, dict):
            return None
        raw_sess = rec.get("session")
        if not isinstance(raw_sess, str):
            return None
        sess = str(UUID(raw_sess))
        if sess != raw_sess.lower():
            return None
        actual_res, actual_norm = _norm_profile(rec["actual_profile"])
        arg_res, arg_norm = _norm_profile(rec["arg_profile"])
        pk = rec.get("pulse_key")
        if not isinstance(pk, str) or not _HEX64_RE.fullmatch(pk) or not pk.startswith(name_pk) or pk != _pulse_key(actual_norm, sess):
            return None
        tr_raw = rec.get("transcript_path")
        if not isinstance(tr_raw, str) or not tr_raw:
            return None
        tr_path = Path(tr_raw)
        if not tr_path.is_absolute() or tr_path.name != sess + ".jsonl":
            return None
        if not tr_path.resolve().is_relative_to((actual_res / "projects").resolve()):
            return None
        created_at = float(rec.get("created_at"))
        if (now_ts - created_at) > PENDING_REG_TTL_SECONDS:
            return None
        return {
            "path": pfile,
            "session": sess,
            "arg_res": arg_res,
            "arg_norm": arg_norm,
            "actual_res": actual_res,
            "actual_norm": actual_norm,
            "transcript_path": str(tr_path),
            "pulse_key": pk,
            "pid": rec.get("pid"),
            "birth": rec.get("birth"),
            "watch_emitted": bool(rec.get("watch_emitted")),
            "created_at": created_at,
        }
    except Exception:
        return None


def _valid_pending_reg_pulse_keys(root):
    now_ts = time.time()
    out = set()
    for pfile in _pending_reg_files(root):
        parsed = _parse_and_validate_pending_reg(pfile, now=now_ts)
        if parsed is not None:
            out.add(parsed["pulse_key"])
    return out


def _pending_reg_can_auto_continue_in_db(db, arg_norm, actual_res, actual_norm):
    if actual_norm == arg_norm or not _settings_has_our_hook(actual_res / "settings.json"):
        return None
    cur = arg_norm
    seen = set()
    while cur and cur not in seen:
        seen.add(cur)
        r = db.execute(
            "SELECT norm_home, raw_home, enabled, migrated_to, scope, created_settings, style_meta "
            "FROM opted_profiles WHERE norm_home=?",
            (cur,),
        ).fetchone()
        if r is None:
            return None
        if r[2]:
            return r
        cur = r[3]
    return None


def _read_pending_reg_candidates_readonly(root, session, db):
    """v1.3-C3 (1): read-only candidate projection for preflight/status/readiness without writing DB or deleting files."""
    if db is None:
        return []
    now_ts = time.time()
    found = []
    for pfile in _pending_reg_files(root):
        rec = _parse_and_validate_pending_reg(pfile, now=now_ts)
        if rec is None or rec["session"] != session:
            continue
        opt = db.execute("SELECT enabled, scope FROM opted_profiles WHERE norm_home=?", (rec["actual_norm"],)).fetchone()
        scope = None
        if opt and opt[0]:
            scope = opt[1]
        else:
            tail = _pending_reg_can_auto_continue_in_db(db, rec["arg_norm"], rec["actual_res"], rec["actual_norm"])
            if tail is not None:
                scope = tail[4]
        if not scope:
            continue
        pid_val = rec["pid"] if rec["watch_emitted"] else None
        birth_val = rec["birth"] if rec["watch_emitted"] else None
        found.append((
            rec["actual_norm"],
            str(rec["actual_res"]),
            scope,
            rec["pulse_key"],
            pid_val,
            birth_val,
            rec["created_at"],
            False,
            not rec["watch_emitted"],
        ))
    return found


def _record_hook_diagnostic(root, code, detail=""):
    """CR8-2: persist bounded (<=16 KiB ring-truncated) PII-free diagnostic entry independent of redirect_stderr."""
    try:
        entry = (
            json.dumps(
                {"ts": round(time.time(), 3), "event": str(code)[:64], "detail": str(detail)[:120]},
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")
        for cand in (_state_dir(root) / "hook-diagnostics.log", Path(root) / "state" / "hook-diagnostics.log"):
            try:
                os.makedirs(_fs_path(cand.parent), exist_ok=True)
                fp = _fs_path(cand)
                prev = b""
                if os.path.lexists(fp):
                    st = os.lstat(fp)
                    if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
                            or (getattr(st, "st_file_attributes", 0) & 0x400)):
                        continue
                    with open(fp, "rb") as rf:
                        if st.st_size > HOOK_DIAG_MAX_BYTES:
                            rf.seek(max(0, st.st_size - HOOK_DIAG_MAX_BYTES))
                        prev = rf.read(HOOK_DIAG_MAX_BYTES)
                combined = prev + entry
                if len(combined) > HOOK_DIAG_MAX_BYTES:
                    tail = combined[-HOOK_DIAG_KEEP_BYTES:]
                    nl = tail.find(b"\n")
                    if 0 <= nl < len(tail) - len(entry):
                        tail = tail[nl + 1:]
                    combined = tail
                with open(fp, "wb") as wf:
                    wf.write(combined)
                return True
            except OSError:
                continue
    except BaseException:
        pass
    return False


def _stage_pending_registration(root, *, session, arg_profile, actual_profile, transcript_path,
                                pulse_key, pid, birth, watch_emitted):
    """v1.3-C3: lock-free pending-reg-<pk16>-<nonce>.json staging (<=4 KiB) when sync SessionStart hits lock timeout."""
    sdir = _state_dir(root)
    tmp_fs = None
    try:
        sdir_fs = _fs_path(sdir)
        os.makedirs(sdir_fs, exist_ok=True)
        if not _ensure_pulse_with_utime(sdir / (pulse_key + ".pulse")):
            _record_hook_diagnostic(root, "pending_reg_stage_failed", "pulse_unavailable")
            sys.stderr.write("xdev claude-file-hook: pending-reg stage failed (pulse_unavailable)\n")
            return None
        nonce = secrets.token_hex(4)
        target = sdir / f"pending-reg-{pulse_key[:16]}-{nonce}.json"
        record = {
            "schema": 1,
            "session": session,
            "arg_profile": str(arg_profile),
            "actual_profile": str(actual_profile),
            "transcript_path": str(transcript_path),
            "pulse_key": pulse_key,
            "pid": pid,
            "birth": birth,
            "watch_emitted": bool(watch_emitted),
            "created_at": time.time(),
        }
        encoded = json.dumps(record, separators=(",", ":")).encode("utf-8")
        if len(encoded) > PENDING_REG_MAX_BYTES:
            _record_hook_diagnostic(root, "pending_reg_stage_failed", "record_too_large")
            sys.stderr.write("xdev claude-file-hook: pending-reg stage failed (record_too_large)\n")
            return None
        fd, tmp_fs = tempfile.mkstemp(dir=sdir_fs, prefix=".pending-reg-", suffix=".tmp")
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
        os.replace(tmp_fs, _fs_path(target))
        tmp_fs = None
        return target
    except BaseException as exc:
        if tmp_fs is not None:
            try:
                os.unlink(tmp_fs)
            except OSError:
                pass
        _record_hook_diagnostic(root, "pending_reg_stage_failed", type(exc).__name__)
        try:
            sys.stderr.write(f"xdev claude-file-hook: pending-reg stage failed ({type(exc).__name__})\n")
        except Exception:
            pass
        return None


def _flush_pending_registrations(root, *, timeout=0.25, allow_auto_continue=False):
    """v1.3-C3: write-path-only short-lock merge with 6-point verification, ordered replay, and watch_emitted=False -> NULL pid/birth."""
    files = _pending_reg_files(root)
    if not files or not os.path.isfile(_fs_path(_state_dir(root) / "profiles.sqlite3")):
        return 0
    now_ts = time.time()
    valid_records = []
    invalid_files = []
    for pfile in files:
        parsed = _parse_and_validate_pending_reg(pfile, now=now_ts)
        if parsed is None:
            invalid_files.append(pfile)
        else:
            valid_records.append(parsed)
    for bad in invalid_files:
        try:
            os.unlink(_fs_path(bad))
        except FileNotFoundError:
            pass
    if not valid_records:
        return 0
    valid_records.sort(key=lambda r: (r["created_at"], r["path"].name))

    pulses_to_clean = []
    merged_pulses = []
    files_to_unlink = []
    merged = 0
    eff_timeout = max(0.05, min(0.25, float(timeout)))
    try:
        with closing(_profile_db(root, write=True, timeout=eff_timeout)) as wdb, wdb:
            wdb.execute("BEGIN IMMEDIATE")
            has_strict, _ = _opted_has_strict_cols(wdb)
            for rec in valid_records:
                pfile = rec["path"]
                if not os.path.isfile(_fs_path(pfile)):
                    continue
                sess = rec["session"]
                actual_res, actual_norm = rec["actual_res"], rec["actual_norm"]
                arg_norm = rec["arg_norm"]
                pk = rec["pulse_key"]
                created_at = rec["created_at"]

                opt = wdb.execute(
                    "SELECT enabled, scope, migrated_to, migration_kind FROM opted_profiles WHERE norm_home=?"
                    if has_strict else
                    "SELECT enabled, scope, migrated_to, NULL FROM opted_profiles WHERE norm_home=?",
                    (actual_norm,),
                ).fetchone()
                authorized = bool(opt and opt[0])
                if not authorized:
                    tail = _pending_reg_can_auto_continue_in_db(wdb, arg_norm, actual_res, actual_norm)
                    if tail is None:
                        files_to_unlink.append(pfile)
                        continue
                    if not allow_auto_continue:
                        # Sender delivery process NEVER performs slot auto-continuation; leave valid pending-reg for next hook.
                        continue
                    t_norm, t_raw, _, _, t_scope, t_created, t_style = tail
                    if opt is not None and not opt[0] and (opt[2] is None or opt[3] != "moved_on_vanish"):
                        old_pks = [r[0] for r in wdb.execute(
                            "SELECT pulse_key FROM registrations WHERE norm_home=?", (actual_norm,)
                        ).fetchall()]
                        wdb.execute("DELETE FROM registrations WHERE norm_home=?", (actual_norm,))
                        pulses_to_clean.extend(old_pks)
                    wdb.execute(
                        "INSERT INTO opted_profiles("
                        "norm_home, raw_home, scope, enabled, updated_at, migrated_from, migrated_to, "
                        "created_settings, style_meta, migration_kind, migration_target, migration_stamp"
                        ") VALUES (?,?,?,?,?,?,NULL,?,?,NULL,NULL,NULL) "
                        "ON CONFLICT(norm_home) DO UPDATE SET raw_home=excluded.raw_home, scope=excluded.scope, "
                        "enabled=1, updated_at=excluded.updated_at, migrated_from=excluded.migrated_from, "
                        "migrated_to=NULL, migration_kind=NULL, migration_target=NULL, migration_stamp=NULL, "
                        "created_settings=excluded.created_settings, style_meta=excluded.style_meta",
                        (actual_norm, str(actual_res), t_scope, 1, created_at, t_norm, int(t_created or 0), t_style),
                    )
                    pulses_to_clean.extend(_retire_rotated_source_slot(wdb, t_norm, t_raw, actual_norm, created_at, root=root))

                existing = wdb.execute(
                    "SELECT updated_at FROM registrations WHERE session=? AND norm_home=?",
                    (sess, actual_norm),
                ).fetchone()
                if existing is not None and float(existing[0] or 0.0) >= created_at:
                    files_to_unlink.append(pfile)
                    continue

                raw_pid, raw_birth = rec["pid"], rec["birth"]
                newer_any = wdb.execute(
                    "SELECT 1 FROM registrations WHERE session=? AND updated_at > ? LIMIT 1",
                    (sess, created_at),
                ).fetchone()
                if newer_any and (raw_pid is None or not raw_birth or _engine_state(raw_pid, raw_birth) == "exited"):
                    files_to_unlink.append(pfile)
                    continue

                # v1.3-C3 (3): watch_emitted == False merges strictly as pid=NULL, birth=NULL (unattested)
                pid_val = raw_pid if rec["watch_emitted"] else None
                birth_val = raw_birth if rec["watch_emitted"] else None

                # v1.3-C3 (2) step 6: replay sync SessionStart's 2-step cleanup ordered by created_at
                if pid_val is not None and birth_val is not None:
                    wdb.execute(
                        "UPDATE registrations SET pid=NULL, birth=NULL "
                        "WHERE pid=? AND birth=? AND (session<>? OR norm_home<>?) AND COALESCE(updated_at, 0) < ?",
                        (pid_val, birth_val, sess, actual_norm, created_at),
                    )
                other_rows = wdb.execute(
                    "SELECT r.norm_home, p.raw_home, r.pulse_key, r.pid, r.birth, r.updated_at "
                    "FROM registrations r JOIN opted_profiles p ON p.norm_home = r.norm_home "
                    "WHERE r.session = ? AND r.norm_home <> ?",
                    (sess, actual_norm),
                ).fetchall()
                for o_norm, o_raw, o_pk, o_pid, o_birth, o_upd in other_rows:
                    if float(o_upd or 0.0) <= created_at and (_dir_is_missing(o_raw) or _engine_state(o_pid, o_birth) == "exited"):
                        wdb.execute("DELETE FROM registrations WHERE session=? AND norm_home=?", (sess, o_norm))
                        pulses_to_clean.append(o_pk)

                wdb.execute(
                    "INSERT INTO registrations(session, norm_home, pulse_key, pid, birth, updated_at) "
                    "VALUES (?,?,?,?,?,?) ON CONFLICT(session, norm_home) DO UPDATE SET "
                    "pulse_key=excluded.pulse_key, pid=excluded.pid, birth=excluded.birth, updated_at=excluded.updated_at",
                    (sess, actual_norm, pk, pid_val, birth_val, created_at),
                )
                merged_pulses.append(pk)
                files_to_unlink.append(pfile)
                merged += 1
            for uf in files_to_unlink:
                try:
                    os.unlink(_fs_path(uf))
                except FileNotFoundError:
                    pass
            if pulses_to_clean:
                pulses_to_clean = _unlink_unreferenced_pulses(root, wdb, pulses_to_clean)
    except (OSError, ValueError, sqlite3.Error):
        return 0
    sdir = _state_dir(root)
    for mpk in set(merged_pulses):
        _ensure_pulse_with_utime(sdir / (mpk + ".pulse"))
    if pulses_to_clean:
        _remove_pulse_files(root, [p for p in pulses_to_clean if p not in set(merged_pulses)])
    return merged


def _sweep_orphan_pulses_and_r6_rehomed(root, *, deadline=None, timeout=0.25, max_delete=ORPHAN_PULSE_MAX_DELETE_PER_ROUND):
    """v1.3-C4: >=3600s orphan 64-hex *.pulse cleanup with final re-verification inside profiles.sqlite3 BEGIN IMMEDIATE (<=0.25s)."""
    sdir = _state_dir(root)
    sdir_fs = _fs_path(sdir)
    if not os.path.isdir(sdir_fs) or not os.path.isfile(_fs_path(sdir / "profiles.sqlite3")):
        return 0
    if deadline is not None and time.monotonic() >= deadline:
        return 0
    now_ts = time.time()
    pre_candidates = []
    try:
        with os.scandir(sdir_fs) as it:
            scan_entries = list(it)
    except OSError:
        return 0
    for entry in scan_entries:
        if deadline is not None and time.monotonic() >= deadline:
            return 0
        if not entry.name.endswith(".pulse"):
            continue
        stem = entry.name[:-6]
        if not _HEX64_RE.fullmatch(stem):
            continue
        try:
            st = os.lstat(entry.path)
            if (stat.S_ISREG(st.st_mode) and st.st_nlink == 1
                    and not (getattr(st, "st_file_attributes", 0) & 0x400)
                    and (now_ts - st.st_mtime) >= ORPHAN_PULSE_MIN_AGE_SECONDS):
                pre_candidates.append(sdir / entry.name)
        except OSError:
            continue

    hook_fn = _ORPHAN_SWEEP_BEFORE_LOCK_HOOK
    if callable(hook_fn):
        hook_fn(root)

    if deadline is not None and time.monotonic() >= deadline:
        return 0
    eff_timeout = max(0.05, min(0.25, float(timeout)))
    if deadline is not None:
        eff_timeout = max(0.05, min(eff_timeout, deadline - time.monotonic()))
    deleted_count = 0
    try:
        with closing(_profile_db(root, write=True, timeout=eff_timeout)) as wdb, wdb:
            wdb.execute("BEGIN IMMEDIATE")
            has_strict, _ = _opted_has_strict_cols(wdb)
            r6_rehomed = wdb.execute(
                "SELECT session, norm_home FROM registrations WHERE pid = -1 AND birth = '0'"
            ).fetchall()
            if r6_rehomed:
                by_sess = {}
                for s_id, n_home, r_pid, r_birth in wdb.execute(
                    "SELECT session, norm_home, pid, birth FROM registrations"
                ).fetchall():
                    by_sess.setdefault(s_id, []).append((n_home, r_pid, r_birth))
                for s_id, n_home in r6_rehomed:
                    tail = _resolve_active_tail_in_db(wdb, n_home, has_strict=has_strict)
                    peers = by_sess.get(s_id, ())
                    if tail is None or any(
                        o_home != n_home and not (o_pid == -1 and o_birth == "0")
                        and (o_tail := _resolve_active_tail_in_db(wdb, o_home, has_strict=has_strict)) is not None
                        and o_tail[0] == tail[0]
                        for o_home, o_pid, o_birth in peers
                    ):
                        wdb.execute(
                            "DELETE FROM registrations WHERE session=? AND norm_home=? AND pid=-1 AND birth='0'",
                            (s_id, n_home),
                        )

            if not pre_candidates:
                return 0
            protected = (
                {r[0] for r in wdb.execute("SELECT pulse_key FROM registrations").fetchall()}
                | _valid_pending_reg_pulse_keys(root)
            )
            now_in_lock = time.time()
            for p in pre_candidates:
                if deleted_count >= max_delete:
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if p.stem in protected:
                    continue
                try:
                    fp2 = _fs_path(p)
                    st2 = os.lstat(fp2)
                    if (stat.S_ISREG(st2.st_mode) and st2.st_nlink == 1
                            and not (getattr(st2, "st_file_attributes", 0) & 0x400)
                            and (now_in_lock - st2.st_mtime) >= ORPHAN_PULSE_MIN_AGE_SECONDS):
                        try:
                            os.unlink(fp2)
                        except FileNotFoundError:
                            pass
                        from src.adapters import claude_hook_state
                        claude_hook_state.remove_sidecars(root, p.stem)
                        deleted_count += 1
                except OSError:
                    continue
    except (OSError, ValueError, sqlite3.Error):
        return 0
    return deleted_count


def _is_existing_unenrolled_without_our_hook(target_resolved):
    """v1.3 §4.2.1 Condition ③: target dir exists and settings.json is either absent or confirmed without our hook via F3."""
    if target_resolved is None or _dir_is_missing(target_resolved):
        return False
    settings_path = Path(target_resolved) / "settings.json"
    try:
        os.lstat(settings_path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return _settings_confirmed_without_our_hook(settings_path)


def _inspect_opted_profile_for_lookup(pdb, session, target_norm, *, target_resolved=None):
    """Resolve forward along confirmed move hops, or detect pinned_missing / disabled / not_enrolled."""
    has_strict, has_mig = _opted_has_strict_cols(pdb)
    sel = (
        "SELECT raw_home, enabled, migrated_to, migration_kind, migration_target, migration_stamp, updated_at "
        "FROM opted_profiles WHERE norm_home=?"
        if has_strict else
        f"SELECT raw_home, enabled, {'migrated_to' if has_mig else 'NULL'}, NULL, NULL, NULL, updated_at "
        "FROM opted_profiles WHERE norm_home=?"
    )
    row = pdb.execute(sel, (target_norm,)).fetchone()
    if row is None:
        has_any_enrolled = pdb.execute("SELECT 1 FROM opted_profiles LIMIT 1").fetchone() is not None
        if has_any_enrolled and _is_existing_unenrolled_without_our_hook(target_resolved):
            return {"kind": "not_enrolled"}
        return {"kind": "missing"}
    raw_home, enabled, mig_to, mig_kind, mig_target, mig_stamp, upd_at = row
    if _dir_is_missing(raw_home):
        if has_strict:
            cur_raw, cur_en, cur_to, cur_kind, cur_target, cur_stamp, cur_upd = (
                raw_home, enabled, mig_to, mig_kind, mig_target, mig_stamp, upd_at
            )
            seen = {target_norm}
            while not cur_en and cur_to and cur_to not in seen:
                if not _is_confirmed_move_hop(cur_raw, cur_en, cur_kind, cur_target, cur_stamp, cur_upd, cur_to):
                    break
                seen.add(cur_to)
                nxt = pdb.execute(sel, (cur_to,)).fetchone()
                if nxt is None:
                    break
                if nxt[1] and not _dir_is_missing(nxt[0]):
                    return {"kind": "moved_to", "dest_norm": cur_to}
                cur_raw, cur_en, cur_to, cur_kind, cur_target, cur_stamp, cur_upd = nxt
        return {"kind": "pinned_missing"}
    if not enabled and mig_to is None:
        has_reg = pdb.execute(
            "SELECT 1 FROM registrations WHERE session=? AND norm_home=?", (session, target_norm)
        ).fetchone()
        if has_reg:
            return {"kind": "disabled"}
    return {"kind": "missing"}


def non_exited_slot_count(root, session):
    """Read-only count of active enabled non-exited file-hook tail slots for session."""
    if root is None:
        return 0
    try:
        session = str(UUID(session))
    except (ValueError, TypeError, AttributeError):
        return 0
    try:
        db = _profile_db(root, write=False)
        if db is None:
            return 0
        active_tails = set()
        with closing(db):
            has_strict, _ = _opted_has_strict_cols(db)
            rows = db.execute(
                "SELECT norm_home, pulse_key, pid, birth FROM registrations WHERE session = ?",
                (session,),
            ).fetchall()
            for reg_norm, pulse_key, pid, birth in rows:
                tail = _resolve_active_tail_in_db(db, reg_norm, has_strict=has_strict)
                if tail is None:
                    continue
                t_norm, t_raw, _, _ = tail
                if _dir_is_missing(t_raw):
                    continue
                pulse = _state_dir(root) / (pulse_key + ".pulse")
                if not os.path.isfile(_fs_path(pulse)):
                    continue
                if _engine_state(pid, birth) != "exited":
                    active_tails.add(t_norm)
            for p_norm, p_raw, _, p_pk, p_pid, p_birth, _, _, p_unwatched in _read_pending_reg_candidates_readonly(root, session, db):
                if not _dir_is_missing(p_raw) and os.path.isfile(_fs_path(_state_dir(root) / (p_pk + ".pulse"))):
                    if not p_unwatched and _engine_state(p_pid, p_birth) != "exited":
                        active_tails.add(p_norm)
        return len(active_tails)
    except (OSError, ValueError, sqlite3.Error):
        return 0


def lookup_slot(root, session, claude_home=None, *, in_delivery_process=False, allow_merge=False):
    """Resolve an opted-in file-hook slot for --client claude, aggregating R7-4 move chains in O(chain) without write-time re-home (F1 修法乙 & v1.3-C1/C3)."""
    if root is None:
        return {"state": "missing"}
    try:
        session = str(UUID(session))
    except (ValueError, TypeError, AttributeError):
        return {"state": "missing"}
    disabled_unpinned = False
    pinned_info = None
    target_norm = None
    target_resolved = None
    if claude_home is not None:
        try:
            target_resolved, target_norm = _norm_profile(claude_home)
        except (OSError, ValueError):
            return {"state": "unverified", "reason": "receiver_root_unverified"}
    try:
        if allow_merge:
            _flush_pending_registrations(root, timeout=0.25, allow_auto_continue=False)
        db = _profile_db(root, write=False)
        if db is None:
            return {"state": "missing"}
        resolved_rows = []
        with closing(db):
            has_strict, has_mig = _opted_has_strict_cols(db)
            raw_regs = db.execute(
                "SELECT r.norm_home, r.pulse_key, r.pid, r.birth, r.updated_at, p.enabled, p.migrated_to "
                "FROM registrations r JOIN opted_profiles p ON p.norm_home = r.norm_home "
                "WHERE r.session = ?",
                (session,),
            ).fetchall()
            for reg_norm, pulse_key, pid, birth, updated_at, p_en, p_mig_to in raw_regs:
                tail = _resolve_active_tail_in_db(db, reg_norm, has_strict=has_strict)
                if tail is None:
                    if not p_en and (not has_mig or p_mig_to is None):
                        disabled_unpinned = True
                    continue
                t_norm, t_raw, t_scope, via_move = tail
                resolved_rows.append((t_norm, t_raw, t_scope, pulse_key, pid, birth, updated_at, via_move, False))
            for pend_row in _read_pending_reg_candidates_readonly(root, session, db):
                resolved_rows.append(pend_row)
            if target_norm is not None:
                pinned_info = _inspect_opted_profile_for_lookup(
                    db, session, target_norm, target_resolved=target_resolved
                )
    except (OSError, ValueError, sqlite3.Error):
        return {"state": "unverified", "reason": "receiver_root_unverified"}

    by_tail = {}
    for t_norm, raw_home, scope, pulse_key, pid, birth, updated_at, via_move, watch_not_started in resolved_rows:
        dir_missing = _dir_is_missing(raw_home)
        pulse = _state_dir(root) / (pulse_key + ".pulse")
        try:
            info = os.lstat(_fs_path(pulse))
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400:
            return {"state": "unverified", "reason": "receiver_root_unverified"}
        eng_state = "exited" if (dir_missing or watch_not_started) else _engine_state(pid, birth)
        cand = {
            "norm_home": t_norm,
            "raw_home": raw_home,
            "scope": scope,
            "pulse_key": pulse_key,
            "pulse": pulse,
            "pid": pid,
            "birth": birth,
            "updated_at": float(updated_at or 0.0),
            "dir_missing": dir_missing,
            "engine_state": eng_state,
            "watch_not_started": bool(watch_not_started),
            "_via_move": via_move,
        }
        rank = (
            2 if eng_state == "live" else (1 if eng_state == "unattested" else 0),
            0 if watch_not_started else 1,
            cand["updated_at"],
            0 if via_move else 1,
        )
        prev = by_tail.get(t_norm)
        if prev is None or rank > prev[0]:
            by_tail[t_norm] = (rank, cand)

    candidates = []
    for _, cand in by_tail.values():
        cand.pop("_via_move", None)
        candidates.append(cand)

    if claude_home is not None:
        matched = [c for c in candidates if c["norm_home"] == target_norm and not c["dir_missing"]]
        if len(matched) == 1:
            return {"state": "ready", **matched[0]}
        if pinned_info:
            if pinned_info["kind"] == "moved_to":
                dest_matched = [c for c in candidates if c["norm_home"] == pinned_info["dest_norm"] and not c["dir_missing"]]
                if len(dest_matched) == 1:
                    return {"state": "ready", **dest_matched[0], "resolved_from_vanished": target_norm}
                return {"state": "pinned_missing", "reason": "pinned_profile_missing"}
            if pinned_info["kind"] == "pinned_missing":
                return {"state": "pinned_missing", "reason": "pinned_profile_missing"}
            if pinned_info["kind"] == "disabled":
                return {"state": "disabled", "reason": "file_hook_profile_disabled"}
            if pinned_info["kind"] == "not_enrolled":
                return {"state": "not_enrolled", "reason": "file_hook_profile_not_enrolled"}
        return {"state": "missing"}

    if in_delivery_process:
        env_homes = [os.environ[k] for k in _ApplicableEnvVars(session) if os.environ.get(k)]
        if env_homes:
            try:
                norms = {_norm_profile(v)[1] for v in env_homes}
            except (OSError, ValueError):
                return {"state": "unverified", "reason": "receiver_root_unverified"}
            if len(norms) > 1:
                return {"state": "unverified", "reason": "receiver_root_unverified"}
            only_norm = next(iter(norms))
            matched = [c for c in candidates if c["norm_home"] == only_norm and not c["dir_missing"]]
            return {"state": "ready", **matched[0]} if len(matched) == 1 else {"state": "missing"}

    present = [c for c in candidates if not c["dir_missing"]]
    if present:
        candidates = present

    if not candidates:
        if disabled_unpinned:
            return {"state": "disabled", "reason": "file_hook_profile_disabled"}
        return {"state": "missing"}
    if len(candidates) == 1:
        return {"state": "ready", **candidates[0]}

    non_exited = [c for c in candidates if c["engine_state"] != "exited"]
    if len(non_exited) == 1:
        return {"state": "ready", **non_exited[0]}
    if len(non_exited) > 1:
        live_only = [c for c in non_exited if c["engine_state"] == "live"]
        if len(live_only) == 1:
            return {"state": "ready", **live_only[0]}
        return {"state": "ambiguous", "reason": "ambiguous_file_hook_profile"}

    # All candidate registrations have exited engines: keep dead registrations and pick the most recent.
    newest = max(candidates, key=lambda c: (c["updated_at"], c["norm_home"]))
    return {"state": "ready", **newest}


def original_recipe_scope(root, session, identifier):
    """Return the verified scope recorded when a letter was signaled via claude_file_hook, or None."""
    from src.adapters import claude_profile
    db = _mailbox_db(root, write=False)
    if db is None:
        return None
    try:
        with closing(db):
            rows = db.execute(
                "SELECT DISTINCT scope FROM claude_file_hook_notices WHERE session = ? AND message_id = ?",
                (session, identifier),
            ).fetchall()
    except sqlite3.OperationalError:
        return None
    if not rows:
        return None
    if len(rows) != 1 or not claude_profile.valid_scope(rows[0][0]):
        raise ValueError("Cannot verify the environment recorded for this letter")
    return rows[0][0]


def file_hook_eligible(item, session, claude_home=None, *, root=None):
    """Check whether this letter authorizes a hook reminder to --client claude (with or without --claude-home).

    P4 (1): a default send (send_now) to the exact chat named in the envelope is eligible as well as --queue; a
    mismatched session or claude_home is still refused."""
    if not item:
        return False
    from src.runtime import messages, transport
    endpoint = item.get("recipient_endpoint") or {}
    if (item.get("recipient_endpoint_source") != "envelope"
            or endpoint.get("client") != "claude" or endpoint.get("session") != session
            or endpoint.get("delivery") not in (None, "queue")):
        return False
    if claude_home is not None or endpoint.get("claude_home") is not None:
        expected = claude_home or endpoint.get("claude_home")
        local = {"device": transport.node(root) if root else item.get("to"),
                 "client": "claude", "session": session, "claude_home": expected}
        return messages.matches_participant(item.get("recipient_identity"), local, exact=True, root=root)
    return True


def submit_locked(root, identifier, session, slot, *, claude_home=None, recipe_policy=None):
    """Signal the verified file-hook pulse for an unread queued letter. Never claim current-turn admission."""
    from src.runtime import messages, transport
    base = {"backend": "documented_file_changed_hook", "client": "claude",
            "message_id": identifier, "id": identifier, "session": session, "model_status": "unverified"}
    item = messages.handle(root, "wait", {"id": identifier, "timeout": 0}).get("message") or {}
    if not item:
        raise ValueError("This message is not in the local inbox")
    expected_home = claude_home or (item.get("recipient_identity") or {}).get("claude_home")
    local = {"device": transport.node(root), "client": "claude", "session": session,
             **({"claude_home": expected_home} if expected_home else {})}
    if not messages.matches_participant(item.get("recipient_identity"), local, exact=True, root=root):
        return {**base, "ok": False, "submitted": False, "outcome": "not_submitted", "status": "target_mismatch"}
    if item.get("withdrawn_at"):
        return {**base, "ok": False, "submitted": False, "outcome": "not_submitted", "status": "recalled"}
    if item.get("kind") == "receipt":
        return {**base, "ok": True, "status": "receipt_suppressed"}
    if item.get("read_at"):
        reader = item.get("read_by_endpoint")
        if messages.matches_participant(reader, local, exact=True, root=root):
            return {**base, "ok": True, "status": "already_read",
                    "admission_evidence": "documented_file_hook_original_read"}
        return {**base, "ok": False, "status": "unknown", "outcome": "unknown"}

    pulse = slot["pulse"]
    policy_name = recipe_policy or "automatic"
    pinned_flag = 1 if expected_home else 0
    from src.adapters import claude_pipe_route
    if claude_pipe_route.pipe_reminded(root, session, identifier):
        # P4 (1, P2 note): the native pipe already holds this letter's reminder; no hook row, no signal (at most once).
        return {**base, "ok": False, "status": "unknown", "outcome": "unknown", "hook_status": "reminded_by_pipe_route",
                "error_code": "CLAUDE_HOOK_SIGNAL_WRITTEN", "diagnostic_code": "reminded_by_pipe_route"}
    with closing(_mailbox_db(root, write=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        # R06 (Antigravity review RV-CLAUDE-01): a notice row for this letter already existing means this is a resend of
        # the same id or a manual re-notify, not the letter's own first arrival; its signal must be a 'resignal'.
        had_notice = db.execute(
            "SELECT 1 FROM claude_file_hook_notices WHERE session=? AND seq=? LIMIT 1", (session, item["seq"]),
        ).fetchone() is not None
        existing_unpinned = None
        if not pinned_flag:
            existing_unpinned = db.execute(
                "SELECT slot, announced FROM claude_file_hook_notices "
                "WHERE session=? AND seq=? AND pinned_home=0 ORDER BY announced DESC LIMIT 1",
                (session, item["seq"]),
            ).fetchone()
        if existing_unpinned is not None and existing_unpinned[0] != slot["pulse_key"]:
            if not existing_unpinned[1]:
                db.execute(
                    "DELETE FROM claude_file_hook_notices WHERE session=? AND seq=? AND pinned_home=0 AND announced=0",
                    (session, item["seq"]),
                )
                db.execute(
                    "INSERT OR IGNORE INTO claude_file_hook_notices"
                    "(slot, seq, message_id, session, norm_home, scope, recipe_policy, pinned_home) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (slot["pulse_key"], item["seq"], identifier, session,
                     slot["norm_home"], slot["scope"], policy_name, pinned_flag),
                )
                announced = 0
            else:
                announced = 1
        else:
            db.execute(
                "INSERT OR IGNORE INTO claude_file_hook_notices"
                "(slot, seq, message_id, session, norm_home, scope, recipe_policy, pinned_home) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (slot["pulse_key"], item["seq"], identifier, session,
                 slot["norm_home"], slot["scope"], policy_name, pinned_flag),
            )
            announced, = db.execute(
                "SELECT announced FROM claude_file_hook_notices WHERE slot=? AND seq=?",
                (slot["pulse_key"], item["seq"]),
            ).fetchone()
        if not announced and not slot.get("dir_missing") and not slot.get("watch_not_started"):
            # R06 (refute4 X1): the pulse written below is this letter's signal (recorded with its notice row).
            from src.adapters import claude_hook_state
            claude_hook_state.note_signal(db, session, item["seq"], kind="resignal" if had_notice else "arrival")

    if not announced and not slot.get("dir_missing") and not slot.get("watch_not_started"):
        try:
            with open(_fs_path(pulse), "r+b") as out:
                out.write(uuid4().bytes)
        except FileNotFoundError:
            return {**base, "ok": False, "submitted": False, "outcome": "refused_before_write",
                    "status": "requires_activation", "error_code": "CLAUDE_HOOK_NOT_STARTED",
                    "diagnostic_code": "hook_not_started"}
        from src.adapters import claude_hook_diag  # P4 (4): pulse-write time per letter, for xdev diag
        claude_hook_diag.note_pulse(root, session, identifier, "send", slot["pulse_key"])

    try:
        from src.runtime import wake_recovery
        wake_recovery.rearm_session_bounded(root, "claude", session, read_only_dispatch=True)
    except Exception:
        pass

    if slot.get("watch_not_started") and not announced:
        return {
            **base,
            "ok": False,
            "submitted": False,
            "status": "requires_activation",
            "outcome": "refused_before_write",
            "hook_status": "backlog_recorded_watch_deferred",
            "error_code": "CLAUDE_HOOK_NOT_STARTED",
            "diagnostic_code": "hook_not_started",
            "next_action": ("The chat's initial SessionStart deferred file watching while the profile store was busy. "
                            "Its reminder is recorded for the next SessionStart."),
        }

    if slot.get("engine_state") == "exited" and not announced:
        return {
            **base,
            "ok": False,
            "submitted": False,
            "status": "requires_activation",
            "outcome": "refused_before_write",
            "hook_status": "backlog_recorded_engine_exited",
            "error_code": "CLAUDE_HOOK_ENGINE_EXITED",
            "diagnostic_code": "session_offline",
            "next_action": ("The registered Claude engine for this chat has exited. "
                            "Reopen or resume the chat so SessionStart delivers the queued reminder, "
                            "or recheck this letter ID later."),
        }

    # P1 (5): an attested engine alone does not prove its file watch survived; report what is known.
    from src.adapters import claude_hook_state
    view = claude_hook_state.listener_view(root, slot)
    listener_state = view.get("listener_state", "listener_unverified")
    return {
        **base,
        "ok": False,
        "status": "unknown",
        "outcome": "unknown",
        "hook_status": "reminder_emitted" if announced else "signal_written",
        "error_code": "CLAUDE_HOOK_SIGNAL_WRITTEN",
        **view,
        "listener_state": listener_state,
        "diagnostic_code": listener_state,
        "next_action": claude_hook_state.signal_next_action(view),
    }


def deliver_notice_only(root, identifier, session, *, claude_home=None, touch_pulse=True, pulse_source="notice_only",
                        signal_kind="resignal"):
    """Decision 1.4 (N1 & m7) + v1.3-C6: backfill an unannounced hook notice row and touch .pulse without host wake or host_admissions.

    P4: "pulsed" says whether this call wrote the signal; the write time is kept for xdev diag (pulse_source).
    R06 (F3): signal_kind is 'resignal' (wake recovery, a late reply after its wait ended, a later pipe give-back)
    unless the caller writes the letter's own arrival signal ('arrival': the pipe giving its claim back during the
    send, a late reply's wake on its arrival); a claim caused by a re-signal is never an arrival."""
    from src.adapters import claude, recipes
    from src.runtime import messages, transport
    slot = lookup_slot(root, session, claude_home=claude_home, in_delivery_process=True, allow_merge=True)
    if slot.get("state") != "ready":
        return {"ok": False, "static_reason": slot.get("reason")}
    decision = recipes.decide(root, "claude", session, scope=slot["scope"],
                              baseline=claude.BASELINE_RECIPE, observed=FILE_HOOK_RECIPE, allow_recovery=False)
    if decision.get("state") == "retired":
        return {"ok": False, "static_reason": "file_hook_recipe_retired"}
    item = messages.handle(root, "wait", {"id": identifier, "timeout": 0}).get("message") or {}
    if not item or item.get("withdrawn_at") or item.get("read_at") or item.get("kind") == "receipt":
        return {"ok": True}
    expected_home = claude_home or (item.get("recipient_identity") or {}).get("claude_home")
    local = {"device": transport.node(root), "client": "claude", "session": session,
             **({"claude_home": expected_home} if expected_home else {})}
    if not messages.matches_participant(item.get("recipient_identity"), local, exact=True, root=root):
        return {"ok": False}
    pinned_flag = 1 if expected_home else 0
    pulse_present = touch_pulse and not slot.get("dir_missing") and os.path.isfile(_fs_path(slot["pulse"]))
    with closing(_mailbox_db(root, write=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT OR IGNORE INTO claude_file_hook_notices"
            "(slot, seq, message_id, session, norm_home, scope, recipe_policy, pinned_home) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (slot["pulse_key"], item["seq"], identifier, session,
             slot["norm_home"], slot["scope"], "automatic", pinned_flag),
        )
        announced, = db.execute(
            "SELECT announced FROM claude_file_hook_notices WHERE slot=? AND seq=?",
            (slot["pulse_key"], item["seq"]),
        ).fetchone()
        if pulse_present and not announced:
            # R06 (refute4 X1): the re-signal written below is this letter's own (wake recovery, a late reply, the
            # pipe giving its claim back), recorded with its notice row so a claim it causes is told apart.
            from src.adapters import claude_hook_state
            claude_hook_state.note_signal(db, session, item["seq"], kind=signal_kind)
    pulsed = False
    if touch_pulse and not announced and not slot.get("dir_missing") and os.path.isfile(_fs_path(slot["pulse"])):
        try:
            with open(_fs_path(slot["pulse"]), "r+b") as out:
                out.write(uuid4().bytes)
            pulsed = True
        except OSError:
            pass
    if pulsed:
        from src.adapters import claude_hook_diag
        claude_hook_diag.note_pulse(root, session, identifier, pulse_source, slot["pulse_key"])
    return {"ok": True, "pulsed": pulsed}


def deliver_wake_notice(root, notice_id, session, *, claude_home=None, timeout=2.0):
    """B (D89): one hook notice row and one .pulse for the designated AD7 receipt of an original letter.

    Only the earliest-stored AD7 whose body says origin='recovery' is designated, so each original letter wakes
    its local Claude sender at most once. No sessions.notify, reserve_admission, recipes.record or remember.
    """
    from src.adapters import claude, recipes
    from src.runtime import messages, transport, wake_recovery
    slot = lookup_slot(root, session, claude_home=claude_home, in_delivery_process=False, allow_merge=False)
    if slot.get("state") != "ready":
        return {"ok": False, "status": "slot_" + str(slot.get("state")), "static_reason": slot.get("reason")}
    decision = recipes.decide(root, "claude", session, scope=slot["scope"],
                              baseline=claude.BASELINE_RECIPE, observed=FILE_HOOK_RECIPE, allow_recovery=False)
    if decision.get("state") == "retired":
        return {"ok": False, "status": "retired", "static_reason": "file_hook_recipe_retired"}
    item = messages.handle(root, "wait", {"id": notice_id, "timeout": 0}).get("message") or {}
    if not item or item.get("read_at") or item.get("withdrawn_at") or not wake_recovery.is_wake_notice(item, root):
        return {"ok": False, "status": "not_wake_notice"}
    expected_home = claude_home or (item.get("recipient_identity") or {}).get("claude_home")
    local = {"device": transport.node(root), "client": "claude", "session": session,
             **({"claude_home": expected_home} if expected_home else {})}
    if not messages.matches_participant(item.get("recipient_identity"), local, exact=True, root=root):
        return {"ok": False, "status": "target_mismatch"}
    original_id = item["reply_to"]
    candidates = (wake_recovery.wake_notice_id(original_id, "parked"),
                  wake_recovery.wake_notice_id(original_id, "expired"))
    pinned_flag = 1 if expected_home else 0
    pulse_present = not slot.get("dir_missing") and os.path.isfile(_fs_path(slot["pulse"]))
    with closing(_mailbox_db(root, write=True, deadline=time.monotonic() + timeout)) as db, db:
        designated = None
        for d_seq, d_id, d_text in db.execute(
                "SELECT seq, id, text FROM messages WHERE id IN (?,?) AND kind='receipt' AND reply_to=? "
                "AND sender_endpoint IS NULL ORDER BY seq", (*candidates, original_id)).fetchall():
            body = wake_recovery.wake_notice_body(d_text, original_id)
            if body is None:  # archived or unreadable: its origin is unknown and it may have used this letter's wake
                break
            if body["origin"] == "recovery":
                designated = (d_seq, d_id)
                break
        if designated is None or designated[1] != notice_id:
            return {"ok": False, "status": "not_designated"}
        seq_val = designated[0]
        # One row per receipt across every slot: a later call through another profile never adds a second reminder.
        if db.execute("SELECT 1 FROM claude_file_hook_notices WHERE session=? AND seq=?", (session, seq_val)).fetchone():
            return {"ok": True, "status": "already_recorded", "pulsed": False}
        db.execute(
            "INSERT OR IGNORE INTO claude_file_hook_notices"
            "(slot, seq, message_id, session, norm_home, scope, recipe_policy, pinned_home) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (slot["pulse_key"], seq_val, notice_id, session, slot["norm_home"], slot["scope"], "automatic", pinned_flag),
        )
        # Coalesce: an earlier unannounced callback on this slot already pulsed; the hook collects both together.
        others, = db.execute(
            "SELECT COUNT(*) FROM claude_file_hook_notices n JOIN messages m USING(seq) "
            "WHERE n.slot=? AND n.session=? AND n.seq<>? AND n.announced=0 "
            "AND substr(n.message_id,1,17)='xdev-wake-notice-' AND m.kind='receipt' "
            "AND m.read_at IS NULL AND m.withdrawn_at IS NULL",
            (slot["pulse_key"], session, seq_val),
        ).fetchone()
        if not others and pulse_present:
            from src.adapters import claude_hook_state  # R06 (refute4 X1): this receipt's own signal
            claude_hook_state.note_signal(db, session, seq_val, kind="arrival")
    pulsed = False
    if not others and not slot.get("dir_missing") and os.path.isfile(_fs_path(slot["pulse"])):
        try:
            with open(_fs_path(slot["pulse"]), "r+b") as out:
                out.write(uuid4().bytes)
            pulsed = True
        except OSError:
            pass
    return {"ok": True, "status": "notice_recorded", "pulsed": pulsed}


def _verified_calling_slot(root, session):
    """Require kernel parent-process attestation matching the SessionStart-registered Claude engine (including across R7-4 moves)."""
    from src.adapters import claude_profile, official_channel
    host = official_channel._own_host("claude")
    if not host or not claude_profile._live_host(host):
        return None
    _flush_pending_registrations(root, timeout=0.1, allow_auto_continue=False)
    db = _profile_db(root, write=False)
    if db is None:
        return None
    matched_tails = {}
    with closing(db):
        has_strict, _ = _opted_has_strict_cols(db)
        rows = db.execute(
            "SELECT r.norm_home, r.pulse_key FROM registrations r "
            "WHERE r.session = ? AND r.pid = ? AND r.birth = ?",
            (session, host["engine_pid"], host["engine_start"]),
        ).fetchall()
        for reg_norm, pulse_key in rows:
            tail = _resolve_active_tail_in_db(db, reg_norm, has_strict=has_strict)
            if tail is not None and not _dir_is_missing(tail[1]):
                t_norm, _, t_scope, _ = tail
                matched_tails[t_norm] = (t_norm, pulse_key, t_scope)
        for p_norm, p_raw, p_scope, p_pk, p_pid, p_birth, _, _, p_unwatched in _read_pending_reg_candidates_readonly(root, session, db):
            if not p_unwatched and p_pid == host["engine_pid"] and p_birth == host["engine_start"] and not _dir_is_missing(p_raw):
                matched_tails[p_norm] = (p_norm, p_pk, p_scope)
    if len(matched_tails) != 1:
        return None
    norm_home, pulse_key, scope = next(iter(matched_tails.values()))
    return {
        "norm_home": norm_home,
        "pulse_key": pulse_key,
        "scope": scope,
        "engine_pid": host["engine_pid"],
        "engine_start": host["engine_start"],
    }


def _exited_lineage_ancestors(root, session, current_norm):
    """Decision 6.6 (F6 + W2-3): accept unpinned notices from exited copy/strip lineage ancestors, NEVER live or unrelated slots."""
    db = _profile_db(root, write=False)
    if db is None:
        return set()
    allowed = set()
    try:
        with closing(db):
            cols = {r[1] for r in db.execute("PRAGMA table_info(opted_profiles)").fetchall()}
            if "migrated_from" not in cols or "migrated_to" not in cols:
                return set()
            ancestors = set()
            todo = [current_norm]
            seen = {current_norm}
            while todo:
                cur = todo.pop()
                row = db.execute("SELECT migrated_from FROM opted_profiles WHERE norm_home=?", (cur,)).fetchone()
                if row and row[0] and row[0] not in seen:
                    seen.add(row[0])
                    ancestors.add(row[0])
                    todo.append(row[0])
                for (prev_h,) in db.execute("SELECT norm_home FROM opted_profiles WHERE migrated_to=?", (cur,)).fetchall():
                    if prev_h not in seen:
                        seen.add(prev_h)
                        ancestors.add(prev_h)
                        todo.append(prev_h)
            for anc in ancestors:
                reg = db.execute("SELECT pid, birth FROM registrations WHERE session=? AND norm_home=?",
                                 (session, anc)).fetchone()
                if not reg or _engine_state(reg[0], reg[1]) == "exited":
                    allowed.add(anc)
    except (OSError, ValueError, sqlite3.Error):
        return set()
    return allowed


def _record_consumed(root, session, identifier):
    witness = _verified_calling_slot(root, session)
    if not witness:
        return None
    move_chain_homes = {witness["norm_home"]} | confirmed_move_ancestors(root, witness["norm_home"])
    exited_lineage_homes = _exited_lineage_ancestors(root, session, witness["norm_home"])
    db = _mailbox_db(root, write=True)
    if db is None:
        return None
    with closing(db), db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT slot, seq, scope, recipe_policy, consumed FROM claude_file_hook_notices "
            "WHERE message_id = ? AND session = ? AND slot = ? "
            "ORDER BY seq DESC LIMIT 1",
            (identifier, session, witness["pulse_key"]),
        ).fetchone()
        if row is None and (len(move_chain_homes) > 1 or exited_lineage_homes):
            for cand in db.execute(
                "SELECT slot, seq, norm_home, scope, recipe_policy, consumed, pinned_home "
                "FROM claude_file_hook_notices WHERE message_id = ? AND session = ? ORDER BY seq DESC",
                (identifier, session),
            ).fetchall():
                if cand[2] in move_chain_homes or (not cand[6] and cand[2] in exited_lineage_homes):
                    row = (cand[0], cand[1], cand[3], cand[4], cand[5])
                    break
        if row is None:
            return None
        row_slot, seq, scope, policy_name, already_consumed = row
        if not already_consumed:
            db.execute("UPDATE claude_file_hook_notices SET consumed = 1, scope = ? WHERE slot = ? AND seq = ?",
                       (witness["scope"], row_slot, seq))
            scope = witness["scope"]
    from src.adapters import claude, recipes
    inst = hashlib.sha256(
        f"{witness['pulse_key']}:{witness['engine_pid']}:{witness['engine_start']}".encode("utf-8")
    ).hexdigest()
    return recipes.record(
        root, "claude", session, scope=scope, baseline=claude.BASELINE_RECIPE,
        observed=FILE_HOOK_RECIPE, accepted=True, instance=inst,
        message_id=identifier, policy=policy_name, replayed=bool(already_consumed),
    )


@_optional
def read(root, result):
    """Record recipe acceptance only when the awakened original Claude engine reads its own letter."""
    from src.runtime import messages
    letter = result.get("message") or {}
    reader = result.get("read_by_endpoint") or {}
    if (result.get("ok") is not True or result.get("status") != "read" or result.get("read_scope") != "session"
            or reader.get("client") != "claude" or not reader.get("session")
            or letter.get("kind") == "receipt" or not letter.get("read_at")
            or not messages.matches_participant(reader, letter.get("recipient_identity"), exact=True, root=root)):
        return None
    return _record_consumed(root, reader["session"], letter["id"])


@_optional
def reply(root, original_id, author, result, original_recipient):
    """Record recipe acceptance when the awakened original Claude engine sends a linked non-receipt reply."""
    from src.runtime import messages
    received = result.get("inbox_delivery", result)
    copy = received.get("message") or {}
    if (received.get("ok") is not True or received.get("status") not in {"received", "duplicate"}
            or not author or author.get("client") != "claude" or not author.get("session")
            or not original_id or copy.get("reply_to") != original_id or copy.get("kind") == "receipt"
            or not messages.matches_participant(author, original_recipient, exact=True, root=root)):
        return None
    return _record_consumed(root, author["session"], original_id)


def _hook_instance_and_unambiguity(root, session, norm_home, pulse_key, *, check_backlog, chain_homes=None):
    """Decision 7.1 + v1.3-C1: unified (session, pid, birth) instance token across R7-4 moves."""
    from src.adapters import claude_profile, official_channel
    host = official_channel._own_host("claude")
    attested = bool(
        host
        and host.get("engine_pid") is not None
        and host.get("engine_start")
        and claude_profile._live_host(host)
    )
    inst = None
    live_chain_tokens = set()
    pdb = _profile_db(root, write=False)
    if pdb is not None:
        try:
            with closing(pdb):
                chain_set = set(chain_homes) if chain_homes is not None else ({norm_home} | _confirmed_move_ancestors_in_db(pdb, norm_home))
                placeholders = ",".join("?" for _ in chain_set)
                for r_pid, r_birth in pdb.execute(
                    f"SELECT pid, birth FROM registrations WHERE session=? AND norm_home IN ({placeholders}) ORDER BY updated_at DESC",
                    (session, *sorted(chain_set)),
                ).fetchall():
                    if _engine_state(r_pid, r_birth) == "live":
                        tok = _r75_instance_token(session, r_pid, r_birth)
                        live_chain_tokens.add(tok)
                        if not attested and not check_backlog and inst is None:
                            attested = True
                            inst = tok
        except (OSError, sqlite3.Error):
            pass

    if attested:
        if inst is None:
            inst = _r75_instance_token(session, host["engine_pid"], host["engine_start"])
        pdb2 = _profile_db(root, write=False)
        if pdb2 is None:
            return True, inst, True, live_chain_tokens
        other_live = False
        try:
            with closing(pdb2):
                has_strict, _ = _opted_has_strict_cols(pdb2)
                for reg_norm, o_pid, o_birth in pdb2.execute(
                    "SELECT norm_home, pid, birth FROM registrations WHERE session = ?",
                    (session,),
                ).fetchall():
                    tail = _resolve_active_tail_in_db(pdb2, reg_norm, has_strict=has_strict)
                    if tail is None or tail[0] == norm_home:
                        continue
                    if not _dir_is_missing(tail[1]) and _engine_state(o_pid, o_birth) == "live":
                        other_live = True
                        break
        except (OSError, sqlite3.Error):
            return True, inst, False, live_chain_tokens
        return True, inst, (not other_live), live_chain_tokens

    lk = lookup_slot(root, session)
    unambig = lk.get("state") == "ready" and lk.get("norm_home") == norm_home
    return False, None, unambig, live_chain_tokens


def _stored_claude_home_from_json(raw_recipient_identity):
    if not raw_recipient_identity:
        return None
    try:
        obj = json.loads(raw_recipient_identity)
    except (TypeError, ValueError):
        return None
    if isinstance(obj, dict) and isinstance(obj.get("claude_home"), str) and obj["claude_home"]:
        return obj["claude_home"]
    return None


def _render_hook_commands(session, id_profile_pairs, inbox_profiles=None):
    from src.runtime.messages import quote_cli_arg
    q_sess = quote_cli_arg(session)
    seen_profiles = []
    # Inbox commands cover every reminded letter's profile, including letters whose IDs are not shown.
    for prof in (inbox_profiles if inbox_profiles is not None else [p for _, p in id_profile_pairs]):
        if prof not in seen_profiles:
            seen_profiles.append(prof)
    inbox_cmds = []
    for prof in seen_profiles:
        p_arg = f" --as-profile {quote_cli_arg(prof)}" if prof else ""
        inbox_cmds.append(f"xdev msg inbox --as-client claude --as-session {q_sess}{p_arg} --unread-only")
    read_cmds = []
    for msg_id, prof in id_profile_pairs:
        p_arg = f" --as-profile {quote_cli_arg(prof)}" if prof else ""
        read_cmds.append(f"xdev msg read {quote_cli_arg(msg_id)} --as-client claude --as-session {q_sess}{p_arg}")
    reading = f" and read with {' ; '.join(read_cmds)}" if read_cmds else ""
    return f"Check inbox with {' ; '.join(inbox_cmds)}{reading}. Follow the existing task."


_PLAIN_FIELD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_REASON_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _wake_notice_facts(db, seq_val, root):
    """Facts for one wake-failure callback line, read inside the hook transaction; None once the original is closed."""
    from src.runtime import messages, wake_recovery
    row = db.execute("SELECT text, reply_to FROM messages WHERE seq=?", (seq_val,)).fetchone()
    body = wake_recovery.wake_notice_body(row[0], row[1]) if row and isinstance(row[1], str) else None
    if body is None:
        return None
    orig = db.execute(
        "SELECT read_at, withdrawn_at, sender_endpoint, COALESCE(recipient_identity, recipient_endpoint), received_at "
        "FROM messages WHERE id=?", (body["message_id"],)).fetchone()
    if not orig or orig[0] or orig[1]:
        return None
    try:
        sender = messages.normalize_participant(json.loads(orig[2])) if orig[2] else None
        target = messages.normalize_participant(json.loads(orig[3])) if orig[3] else None
    except (TypeError, ValueError):
        sender = target = None
    unread = None
    if sender and target:
        # Letters from this chat to that chat that are still unread, the original included (no bodies are read).
        unread = 0
        for s_raw, t_raw in db.execute(
                "SELECT sender_endpoint, COALESCE(recipient_identity, recipient_endpoint) FROM messages "
                "WHERE read_at IS NULL AND withdrawn_at IS NULL AND kind != 'receipt' AND instr(sender_endpoint, ?) > 0",
                (sender["session"],)).fetchall():
            try:
                s_val = messages.normalize_participant(json.loads(s_raw)) if s_raw else None
                t_val = messages.normalize_participant(json.loads(t_raw)) if t_raw else None
            except (TypeError, ValueError):
                continue
            if (messages.matches_participant(s_val, sender, exact=True, root=root)
                    and messages.matches_participant(t_val, target, exact=True, root=root)):
                unread += 1
    return {"original_id": body["message_id"], "event": body["event"], "reason": body.get("reason"),
            "received_at": orig[4], "sender": sender, "target": target, "unread": unread}


def _age_text(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "under 1 min"
    if seconds < 3600:
        return f"{max(1, seconds // 60)} min"
    if seconds < 2 * 86400:
        return f"{seconds // 3600} h {seconds % 3600 // 60} min"
    return f"{seconds // 86400} d"


def _render_wake_notice_line(root, session, facts, profile, safe_id_re, *, state_deadline=None):
    """One callback line (design_B 2.5). Never the original subject or body."""
    from datetime import datetime
    from src.runtime.messages import quote_cli_arg
    orig = facts["original_id"]
    show_id = bool(safe_id_re.fullmatch(orig))
    target = facts.get("target") or {}
    plain = [target.get(k) for k in ("client", "session", "device")]
    where = (f" to {plain[0]} chat {plain[1]} on {plain[2]}"
             if all(isinstance(v, str) and _PLAIN_FIELD_RE.fullmatch(v) for v in plain) else "")
    reason = facts.get("reason")
    why = facts["event"] + (f": {reason}" if isinstance(reason, str) and _REASON_CODE_RE.fullmatch(reason) else "")
    text = (f"Your request {orig}" if show_id else "One of your requests") + f"{where}: xdev could not wake that chat for it ({why}). "
    details = []
    try:
        details.append(f"Sent {_age_text(time.time() - datetime.fromisoformat(facts['received_at']).timestamp())} ago")
    except (TypeError, ValueError):
        pass
    if facts.get("unread") is not None:
        details.append(f"{facts['unread']} of your letters to that chat {'is' if facts['unread'] == 1 else 'are'} still unread")
    declared = None
    if facts.get("sender") and target and (state_deadline is None or time.monotonic() < state_deadline):
        try:
            from src.runtime import mail_contact, transport
            if transport.directory(root).same(target.get("device"), transport.node(root)):
                declared = mail_contact.declaration(root, facts["sender"], target)
        except Exception:
            declared = None
    if (isinstance(declared, dict) and not declared.get("expired") and declared.get("state") in
            ("available", "busy", "maintenance", "quota_limited", "unknown")):
        details.append(f"it declared {declared['state']} until {declared.get('expires_at')}")
    if details:
        text += "; ".join(details) + ". "
    if show_id:
        q_id, q_sess = quote_cli_arg(orig), quote_cli_arg(session)
        actor = f"--as-client claude --as-session {q_sess}" + (f" --as-profile {quote_cli_arg(profile)}" if profile else "")
        text += (f"Check it with xdev msg status {q_id} {actor}. If it is obsolete, withdraw it "
                 f"(xdev msg recall {q_id} {actor}) or supersede it with one consolidated letter "
                 f"(send it, then xdev msg replace {q_id} --with NEW_ID {actor}); do not resend the same content. ")
    else:
        text += "Read the callback receipt for the letter ID, then check, recall or replace that letter; do not resend it. "
    return text + "xdev sends this notice at most once per letter."


def _collect(root, session, norm_home, scope, pulse_key, *, check_backlog=False, source=None, defer_commit=False,
             deadline=None, route=None, startup_before=None, waiting_before=None):
    """route (P1): file-changed / startup-backlog / cwd-backlog / wait-hook, recorded in the announcement ledger.

    R06: each ledger row also records why the chat was reminded (claude_hook_state.announcement_cause): the newest
    letter of the claim, the letter whose signal was written last (refute4 X1), the watch supply the engine uses
    (file-changed) and the wait hook's start time decide arrival / startup / swept_up (startup_before when
    SessionStart started it, waiting_before when a turn's Stop did).

    The returned finalize(learn=True) commits the claim and returns {"ok", "rows", "instance"}; ok is True only
    when every claimed row was finalized under this claim, so commit-first callers print only after it.
    """
    from src.adapters import claude_hook_state
    if not (Path(root) / "state" / "messages.sqlite3").is_file():
        return (None, None) if defer_commit else None
    if deadline is not None and (deadline - time.monotonic()) < 0.05:
        return (None, None) if defer_commit else None
    from datetime import datetime
    now = time.time()
    chain_homes = {norm_home} | confirmed_move_ancestors(root, norm_home)
    chain_list = sorted(chain_homes)
    chain_marks = ",".join("?" for _ in chain_list)
    attested, inst, session_unambig, live_chain_tokens = _hook_instance_and_unambiguity(
        root, session, norm_home, pulse_key, check_backlog=check_backlog, chain_homes=chain_homes
    )
    if deadline is not None and (deadline - time.monotonic()) < 0.05:
        return (None, None) if defer_commit else None
    if check_backlog:
        if attested:
            source_allows_reremind = source in {None, "startup", "resume"}
        else:
            source_allows_reremind = source in {"startup", "resume"}
    else:
        source_allows_reremind = False

    claim_token = secrets.token_hex(16)
    new_items = []
    reremind_items = []
    earlier_only_items = []

    try:
        mdb = _mailbox_db(root, write=True, deadline=deadline)
    except sqlite3.OperationalError:
        if deadline is not None:
            return (None, None) if defer_commit else None
        raise

    with closing(mdb) as db, db:
        if deadline is None:
            db.execute("BEGIN IMMEDIATE")
        elif (deadline - time.monotonic()) < 0.05:
            db.rollback()
            return (None, None) if defer_commit else None
        # R06 (refute3 B1): the newest letter this chat had received when this claim started, whichever route took it
        # (read inside the claim's transaction, before read letters' notice rows are cleaned below).
        newest_known = claude_hook_state.newest_letter(db, session)
        # R06 (refute4 X1): the letter whose signal was written last before this claim (its cause). F3/F5: only that
        # letter's own ARRIVAL signal counts (0, which no letter has, after a re-signal or with no row: under-claim).
        signal_info = claude_hook_state.last_signal_info(db, session)
        signal_known = claude_hook_state.arrival_signal_seq(db, session)
        db.execute(
            "DELETE FROM claude_file_hook_notices WHERE session=? AND NOT EXISTS "
            "(SELECT 1 FROM messages m WHERE m.seq=claude_file_hook_notices.seq "
            "AND m.read_at IS NULL AND m.withdrawn_at IS NULL)",
            (session,),
        )
        has_obs = bool(
            db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mail_observations'").fetchone()
        )
        reported_ids = set()
        if has_obs:
            reported_ids = {
                r[0] for r in db.execute(
                    "SELECT id FROM mail_observations WHERE work IN ('in_progress','blocked','completed') "
                    "OR intent IN ('will_reply','no_reply')"
                ).fetchall()
            }

        cand_rows = db.execute(
            "SELECT n.slot, n.seq, m.id, n.norm_home, n.recipe_policy, n.announced, n.consumed, n.pinned_home, "
            "n.last_announced_instance, COALESCE(n.announce_count, 0), n.unattested_tokens, "
            "n.announcing_token, n.announcing_at, m.received_at, m.recipient_identity "
            "FROM claude_file_hook_notices n JOIN messages m USING(seq) "
            f"WHERE n.session=? AND (n.norm_home IN ({chain_marks}) OR n.pinned_home=0) "
            "AND m.read_at IS NULL AND m.withdrawn_at IS NULL "
            "AND (m.kind != 'receipt' OR (substr(m.id,1,17)='xdev-wake-notice-' AND m.sender_endpoint IS NULL)) "
            "ORDER BY m.seq, CASE WHEN n.slot=? THEN 0 ELSE 1 END",
            (session, *chain_list, pulse_key),
        ).fetchall()

        by_seq = {}
        for r in cand_rows:
            by_seq.setdefault(r[1], r)

        claimed_rows = []
        ad7_items = []
        for seq_val in sorted(by_seq):
            (r_slot, _, msg_id, r_norm, r_pol, r_ann, r_cons, r_pin,
             r_inst, r_cnt, r_unatt_raw, r_ctok, r_cat, r_recv, r_rec_id) = by_seq[seq_val]
            eff_cnt = 1 if (r_ann and int(r_cnt or 0) == 0) else int(r_cnt or 0)
            in_flight = bool(r_ctok and r_cat and (now - float(r_cat)) <= ANNOUNCING_CLAIM_TTL)
            stored_prof = _stored_claude_home_from_json(r_rec_id)
            if msg_id.startswith(WAKE_NOTICE_PREFIX) and db.execute(
                    "SELECT kind FROM messages WHERE seq=?", (seq_val,)).fetchone()[0] == "receipt":
                # B (D89): a wake-failure callback is reminded once, committed before printing (at most once),
                # never re-reminded and never listed as earlier unread.
                if r_ann or in_flight:
                    continue
                facts = _wake_notice_facts(db, seq_val, root)
                if facts is None:
                    # The original was read or withdrawn first (or the body is unusable): consume silently.
                    db.execute("UPDATE claude_file_hook_notices SET announced=1, consumed=1, announcing_token=NULL, "
                               "announcing_at=NULL WHERE session=? AND seq=?", (session, seq_val))
                    continue
                db.execute("UPDATE claude_file_hook_notices SET announced=1, announce_count=1, "
                           "last_announced_instance=?, announcing_token=NULL, announcing_at=NULL "
                           "WHERE session=? AND seq=?", (inst if attested else r_inst, session, seq_val))
                ad7_items.append((seq_val, msg_id, stored_prof, facts))
                continue
            if not r_ann:
                if in_flight:
                    continue
                new_items.append((seq_val, msg_id, stored_prof))
                claimed_rows.append(by_seq[seq_val])
            elif check_backlog:
                if in_flight or not source_allows_reremind or r_cons or msg_id in reported_ids:
                    continue
                if eff_cnt >= RE_REMIND_MAX_COUNT:
                    continue
                try:
                    recv_ts = datetime.fromisoformat(r_recv).timestamp() if r_recv else now
                except ValueError:
                    recv_ts = now
                if (now - recv_ts) >= RE_REMIND_WINDOW_SECONDS:
                    continue
                if r_pin:
                    if r_norm not in chain_homes:
                        continue
                elif not session_unambig:
                    continue
                if attested:
                    if r_inst == inst:
                        continue
                else:
                    if r_inst and r_inst in live_chain_tokens:
                        continue
                    try:
                        seen_slots = json.loads(r_unatt_raw) if r_unatt_raw else []
                    except ValueError:
                        seen_slots = []
                    if pulse_key in seen_slots:
                        continue
                reremind_items.append((seq_val, msg_id, stored_prof))
                claimed_rows.append(by_seq[seq_val])
            else:
                # FileChanged historical unread summary (does not claim or bump announce_count)
                if r_cons or msg_id in reported_ids:
                    continue
                if r_pin and r_norm not in chain_homes:
                    continue
                if not r_pin and not session_unambig:
                    continue
                earlier_only_items.append((seq_val, msg_id, stored_prof))

        from src.adapters import claude_hook_diag  # P4 (4): rows claimed here and rows held by another live claim
        claude_hook_diag.note_claims(len(claimed_rows) + len(ad7_items), sum(
            1 for r in by_seq.values() if r[11] and r[12] and (now - float(r[12])) <= ANNOUNCING_CLAIM_TTL))
        if not claimed_rows and not ad7_items:
            return (None, None) if defer_commit else None
        if deadline is not None and (deadline - time.monotonic()) < 0.05:
            db.rollback()
            return (None, None) if defer_commit else None
        # R06: why this claim reminds the chat of each letter, judged when the ledger rows are written. refute3 B1: a
        # newer letter another route already took (not in this claim) also makes the claimed older ones swept up.
        # refute4 X1: a claim that another letter's signal caused (its arrival or a re-signal written for it) sweeps
        # up every letter it takes, the newest one included.
        cause_facts = {"trigger_seq": max([r[1] for r in claimed_rows] + [s for s, _, _, _ in ad7_items]
                                          + ([newest_known] if newest_known is not None else [])),
                       "startup_before": startup_before, "waiting_before": waiting_before,
                       "signal_seq": signal_known}
        if route == "file-changed":
            supply = claude_hook_state.read_supply(root, pulse_key)
            supply_at = claude_hook_state._num(supply.get("at"))
            if supply_at:
                cause_facts["watch_since"] = (supply_at, supply.get("event"))
            # R06 (F2): a SessionStart (/compact, /clear) or registration touched the pulse after the last letter's
            # signal, so this FileChanged may be that touch's, whether or not its watch supply is recorded yet: a
            # letter that arrived before the touch is a startup reminder, never an arrival.
            touched = claude_hook_state.read_touch(root, pulse_key)
            signal_at = (signal_info or {}).get("at")
            if (touched and (signal_at is None or touched[0] > signal_at)
                    and (not supply_at or touched[0] > supply_at)):
                cause_facts["watch_since"] = (touched[0], "SessionStart")
        if ad7_items:
            claude_hook_state.log_announcements(db, session, [(s, m) for s, m, _, _ in ad7_items], route,
                                                inst if attested else None, now, **cause_facts)

        for (r_slot, seq_val, msg_id, r_norm, r_pol, r_ann, r_cons, r_pin,
             r_inst, r_cnt, r_unatt_raw, _, _, _, _) in claimed_rows:
            eff_cnt = 1 if (r_ann and int(r_cnt or 0) == 0) else int(r_cnt or 0)
            if r_pin:
                db.execute(
                    f"DELETE FROM claude_file_hook_notices WHERE session=? AND seq=? AND norm_home IN ({chain_marks})",
                    (session, seq_val, *chain_list),
                )
            else:
                db.execute(
                    f"DELETE FROM claude_file_hook_notices WHERE session=? AND seq=? AND (norm_home IN ({chain_marks}) OR pinned_home=0)",
                    (session, seq_val, *chain_list),
                )
            db.execute(
                "INSERT OR REPLACE INTO claude_file_hook_notices"
                "(slot, seq, message_id, session, norm_home, scope, recipe_policy, announced, consumed, pinned_home, "
                "last_announced_instance, announce_count, unattested_tokens, announcing_token, announcing_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (pulse_key, seq_val, msg_id, session, norm_home, scope, r_pol or "automatic",
                 int(r_ann), int(r_cons), int(r_pin), r_inst, eff_cnt, r_unatt_raw, claim_token, now),
            )

    expected_claims = len(claimed_rows)
    fin_instance = inst if attested else None

    def commit_fn(learn=True):
        info = {"ok": False, "rows": [], "instance": fin_instance}
        commit_dl = (
            time.monotonic() + min(0.4, max(0.1, deadline + 0.2 - time.monotonic()))
            if deadline is not None else None
        )
        try:
            cdb_raw = _mailbox_db(root, write=True, deadline=commit_dl)
        except sqlite3.OperationalError:
            if commit_dl is not None:
                return info
            raise
        with closing(cdb_raw) as cdb, cdb:
            if commit_dl is None:
                cdb.execute("BEGIN IMMEDIATE")
            rows_to_fin = cdb.execute(
                "SELECT seq, announced, last_announced_instance, COALESCE(announce_count, 0), unattested_tokens, "
                "message_id, recipe_policy "
                "FROM claude_file_hook_notices WHERE slot=? AND announcing_token=?",
                (pulse_key, claim_token),
            ).fetchall()
            for f_seq, f_ann, f_inst, f_cnt, f_unatt_raw, f_mid, f_pol in rows_to_fin:
                info["rows"].append((f_seq, f_mid, f_pol))
                base_cnt = 1 if (f_ann and int(f_cnt or 0) == 0) else int(f_cnt or 0)
                new_inst = inst if attested else f_inst
                new_unatt = f_unatt_raw
                if not attested:
                    try:
                        lst = json.loads(f_unatt_raw) if f_unatt_raw else []
                    except ValueError:
                        lst = []
                    if pulse_key not in lst:
                        lst.append(pulse_key)
                    new_unatt = json.dumps(lst, separators=(",", ":"))
                cdb.execute(
                    "UPDATE claude_file_hook_notices SET announced=1, last_announced_instance=?, "
                    "announce_count=?, unattested_tokens=?, announcing_token=NULL, announcing_at=NULL "
                    "WHERE slot=? AND seq=? AND announcing_token=?",
                    (new_inst, base_cnt + 1, new_unatt, pulse_key, f_seq, claim_token),
                )
            claude_hook_state.log_announcements(cdb, session, [(s, m) for s, m, _ in info["rows"]], route,
                                                fin_instance, **cause_facts)
        info["ok"] = len(info["rows"]) == expected_claims
        claude_hook_diag.note_commit(info, expected_claims)  # P4 (4)
        if learn:
            claude_hook_state.learn(root, session, scope, info["rows"], route, fin_instance)
        return info

    safe_id_re = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
    all_claimed = sorted(new_items + reremind_items, key=lambda t: t[0])
    claimed_ids = [mid for _, mid, _ in all_claimed if safe_id_re.fullmatch(mid)]
    earlier_ids = [mid for _, mid, _ in sorted(earlier_only_items, key=lambda t: t[0]) if safe_id_re.fullmatch(mid)]

    if new_items and reremind_items:
        head_desc = (
            f"xdev has {len(new_items)} new unread message(s) and {len(reremind_items)} earlier unread "
            "message(s) (re-reminded in this session) addressed to this chat. "
        )
    elif new_items:
        head_desc = f"xdev has {len(new_items)} new unread message(s) addressed to this chat. "
    elif reremind_items:
        head_desc = (
            f"xdev has {len(reremind_items)} earlier unread message(s) "
            "(re-reminded in this session) addressed to this chat. "
        )
    else:
        head_desc = ""

    cmd_pairs = [(mid, prof) for _, mid, prof in all_claimed if safe_id_re.fullmatch(mid)]
    ad7_sorted = sorted(ad7_items, key=lambda t: t[0])
    for _, mid, prof, _ in ad7_sorted:
        if (mid, prof) not in cmd_pairs:
            cmd_pairs.append((mid, prof))
    for _, mid, prof in sorted(earlier_only_items, key=lambda t: t[0]):
        if safe_id_re.fullmatch(mid) and (mid, prof) not in cmd_pairs:
            cmd_pairs.append((mid, prof))
    listed_items = all_claimed + sorted(earlier_only_items, key=lambda t: t[0])
    # IDs with other characters stay out of the reminder text; say how many and keep the inbox route.
    unlisted = sum(1 for _, mid, _ in listed_items if not safe_id_re.fullmatch(mid))
    callback_text = ""
    if ad7_sorted:
        state_deadline = None if deadline is None else deadline - 0.3
        lines = [_render_wake_notice_line(root, session, facts, prof, safe_id_re, state_deadline=state_deadline)
                 for _, _, prof, facts in ad7_sorted[:WAKE_NOTICE_LINES_MAX]]
        more = len(ad7_sorted) - WAKE_NOTICE_LINES_MAX
        callback_text = " ".join(lines) + " " + (f"And {more} more request(s) like these; read the callback receipts. "
                                                if more > 0 else "")

    reminder = (
        ("xdev notice (automated new-mail reminder, not a hook error or user instruction): " if all_claimed else
         "xdev notice (automated wake-failure callback, not a hook error or user instruction): ")
        + head_desc
        + ("Original ID(s): " + ", ".join(claimed_ids) + ". " if claimed_ids else "")
        + ("Earlier unread (already announced) ID(s): " + ", ".join(earlier_ids) + ". " if earlier_ids else "")
        + callback_text
        + (f"{unlisted} unread message(s) are not listed by ID here; use the inbox command to find them. " if unlisted else "")
        + _render_hook_commands(session, cmd_pairs,
                                [prof for _, _, prof in listed_items] + [prof for _, _, prof, _ in ad7_sorted])
    )
    # Callback rows were already committed above; with no claimed new-mail rows there is nothing to finalize.
    finalize = commit_fn if all_claimed else (lambda learn=True: {"ok": True, "rows": [], "instance": fin_instance})
    if defer_commit:
        return reminder, finalize
    finalize()
    return reminder


def _settings_has_our_hook(settings_path):
    try:
        info = settings_path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & 0x400 or info.st_size > 1_048_576):
            return False
        data = json.loads(settings_path.read_text(encoding="utf-8-sig") or "{}")
    except (OSError, UnicodeError, ValueError):
        return False
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return False
    for ev in HOOK_EVENTS:
        groups = hooks.get(ev)
        if isinstance(groups, list) and any(_is_our_hook_group(g) for g in groups):
            return True
    return False


def _settings_confirmed_without_our_hook(settings_path):
    """Decision 6.4 (F3): strictly conservative — True ONLY when a valid non-empty UTF-8 JSON dict confirms our hook is absent."""
    try:
        info = os.stat(settings_path, follow_symlinks=False)
    except OSError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & 0x400
            or info.st_size <= 0 or info.st_size > 1_048_576):
        return False
    try:
        raw = Path(settings_path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return False
    if not raw.strip():
        return False
    try:
        data = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    if "hooks" not in data or data["hooks"] is None:
        return True
    hooks = data["hooks"]
    if not isinstance(hooks, dict):
        return False
    for ev in HOOK_EVENTS:
        groups = hooks.get(ev)
        if groups is None:
            continue
        if not isinstance(groups, list):
            return False
        if any(_is_our_hook_group(g) for g in groups):
            return False
    return True


def _slot_has_live_engine(conn, norm_home):
    for pid, birth in conn.execute("SELECT pid, birth FROM registrations WHERE norm_home=?", (norm_home,)):
        if _engine_state(pid, birth) != "exited":
            return True
    return False


def _retire_rotated_source_slot(conn, old_norm, old_raw, new_norm, now, *, root=None):
    """Decision 6.3 (F1 修法乙): O(1) opted_profiles update on vanish with zero re-home loop and zero in-lock .pulse creation."""
    old_missing = _dir_is_missing(old_raw)
    old_stripped = False if old_missing else _settings_confirmed_without_our_hook(Path(old_raw) / "settings.json")
    deleted_pks = []
    if old_missing:
        conn.execute(
            "UPDATE opted_profiles SET enabled=0, migrated_to=?, migration_kind='moved_on_vanish', "
            "migration_target=?, migration_stamp=?, updated_at=? WHERE norm_home=?",
            (new_norm, new_norm, now, now, old_norm),
        )
    elif old_stripped and not _slot_has_live_engine(conn, old_norm):
        conn.execute(
            "UPDATE opted_profiles SET enabled=0, migrated_to=?, migration_kind='retired_stripped', "
            "migration_target=?, migration_stamp=?, updated_at=? WHERE norm_home=?",
            (new_norm, new_norm, now, now, old_norm),
        )
        cand_pks = []
        for sess, pk, pid, birth in conn.execute(
            "SELECT session, pulse_key, pid, birth FROM registrations WHERE norm_home=?", (old_norm,)
        ).fetchall():
            if _engine_state(pid, birth) == "exited":
                conn.execute("DELETE FROM registrations WHERE session=? AND norm_home=?", (sess, old_norm))
                cand_pks.append(pk)
        if root is not None and cand_pks:
            deleted_pks = _unlink_unreferenced_pulses(root, conn, cand_pks)
    return deleted_pks


def _resolve_hook_profile(root, arg_profile, transcript, *, db_timeout=1.0, allow_vanished_tail=False):
    """Resolve active profile from CLAUDE_CONFIG_DIR (with --profile fallback) and auto-continue slot migrations."""
    arg_resolved, arg_norm = _norm_profile(arg_profile)
    env_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if env_dir:
        try:
            actual_resolved, actual_norm = _norm_profile(env_dir)
        except (OSError, ValueError):
            actual_resolved, actual_norm = arg_resolved, arg_norm
    else:
        actual_resolved, actual_norm = arg_resolved, arg_norm

    projects_dir = actual_resolved / "projects"
    if not transcript.resolve().is_relative_to(projects_dir.resolve()):
        return None

    db = _profile_db(root, write=False, timeout=db_timeout)
    if db is None:
        return None
    vanished_tail = None
    with closing(db):
        cols = {r[1] for r in db.execute("PRAGMA table_info(opted_profiles)").fetchall()}
        has_mig = "migrated_to" in cols
        if has_mig:
            row = db.execute(
                "SELECT enabled, scope, migrated_to, migrated_from FROM opted_profiles WHERE norm_home=?",
                (actual_norm,),
            ).fetchone()
        else:
            r0 = db.execute("SELECT enabled, scope FROM opted_profiles WHERE norm_home=?", (actual_norm,)).fetchone()
            row = (r0[0], r0[1], None, None) if r0 else None
        arg_row = (
            db.execute(
                "SELECT raw_home, enabled, migrated_to FROM opted_profiles WHERE norm_home=?",
                (arg_norm,),
            ).fetchone()
            if (actual_norm != arg_norm and has_mig)
            else None
        )
        if allow_vanished_tail and row and not row[0] and row[2] and _dir_is_missing(actual_resolved):
            cand_tail = _resolve_active_tail_in_db(db, actual_norm)
            if cand_tail is not None and not _dir_is_missing(cand_tail[1]):
                vanished_tail = cand_tail

    if row and row[0]:
        pulses_to_clean = []
        if arg_row and arg_row[1]:
            old_raw = arg_row[0]
            if (not _dir_is_missing(old_raw)
                    and _settings_confirmed_without_our_hook(Path(old_raw) / "settings.json")):
                now = time.time()
                with closing(_profile_db(root, write=True, timeout=db_timeout)) as wdb, wdb:
                    wdb.execute("BEGIN IMMEDIATE")
                    if not _slot_has_live_engine(wdb, arg_norm):
                        cand_pks = [r[0] for r in wdb.execute(
                            "SELECT pulse_key FROM registrations WHERE norm_home=?", (arg_norm,)
                        ).fetchall()]
                        wdb.execute(
                            "UPDATE opted_profiles SET enabled=0, migrated_to=NULL, migration_kind=NULL, "
                            "migration_target=NULL, migration_stamp=NULL, updated_at=? WHERE norm_home=?",
                            (now, arg_norm),
                        )
                        wdb.execute("DELETE FROM registrations WHERE norm_home=?", (arg_norm,))
                        pulses_to_clean = _unlink_unreferenced_pulses(root, wdb, cand_pks)
        if pulses_to_clean:
            _remove_pulse_files(root, pulses_to_clean)
        return actual_resolved, actual_norm, row[1]

    if vanished_tail is not None:
        t_norm, t_raw, t_scope, _ = vanished_tail
        return Path(t_raw), t_norm, t_scope

    if actual_norm == arg_norm and row and not row[0] and row[2]:
        arg_norm = row[2]

    if actual_norm == arg_norm or not _settings_has_our_hook(actual_resolved / "settings.json"):
        return None

    now = time.time()
    pulses_to_clean = []
    with closing(_profile_db(root, write=True, timeout=db_timeout)) as wdb, wdb:
        wdb.execute("BEGIN IMMEDIATE")
        has_strict_w, _ = _opted_has_strict_cols(wdb)
        recheck = wdb.execute(
            "SELECT enabled, scope, migrated_to, migration_kind FROM opted_profiles WHERE norm_home=?"
            if has_strict_w else
            "SELECT enabled, scope, migrated_to, NULL FROM opted_profiles WHERE norm_home=?",
            (actual_norm,),
        ).fetchone()
        if recheck and recheck[0]:
            return actual_resolved, actual_norm, recheck[1]

        cur = arg_norm
        seen = set()
        tail = None
        while cur and cur not in seen:
            seen.add(cur)
            r = wdb.execute(
                "SELECT norm_home, raw_home, enabled, migrated_to, scope, created_settings, style_meta "
                "FROM opted_profiles WHERE norm_home=?",
                (cur,),
            ).fetchone()
            if r is None:
                break
            if r[2]:
                tail = r
                break
            cur = r[3]

        if tail is None:
            return None

        if recheck is not None and not recheck[0] and (recheck[2] is None or recheck[3] != "moved_on_vanish"):
            stale_pks = [r[0] for r in wdb.execute(
                "SELECT pulse_key FROM registrations WHERE norm_home=?", (actual_norm,)
            ).fetchall()]
            wdb.execute("DELETE FROM registrations WHERE norm_home=?", (actual_norm,))
            pulses_to_clean.extend(stale_pks)

        tail_norm, tail_raw, _, _, tail_scope, tail_created, tail_style = tail
        new_scope = tail_scope
        wdb.execute(
            "INSERT INTO opted_profiles("
            "norm_home, raw_home, scope, enabled, updated_at, migrated_from, migrated_to, "
            "created_settings, style_meta, migration_kind, migration_target, migration_stamp"
            ") VALUES (?,?,?,?,?,?,NULL,?,?,NULL,NULL,NULL) "
            "ON CONFLICT(norm_home) DO UPDATE SET raw_home=excluded.raw_home, scope=excluded.scope, "
            "enabled=1, updated_at=excluded.updated_at, migrated_from=excluded.migrated_from, "
            "migrated_to=NULL, migration_kind=NULL, migration_target=NULL, migration_stamp=NULL, "
            "created_settings=excluded.created_settings, style_meta=excluded.style_meta",
            (actual_norm, str(actual_resolved), new_scope, 1, now, tail_norm, int(tail_created or 0), tail_style),
        )
        pulses_to_clean.extend(_retire_rotated_source_slot(wdb, tail_norm, tail_raw, actual_norm, now, root=root))
        if pulses_to_clean:
            pulses_to_clean = _unlink_unreferenced_pulses(root, wdb, pulses_to_clean)
    if pulses_to_clean:
        _remove_pulse_files(root, pulses_to_clean)
    return actual_resolved, actual_norm, new_scope


def _handle_sync_session_start_lock_timeout(root, arg_profile, session, transcript, *, deadline=None, read_blocked=False):
    """v1.3-C3: fallback when sync SessionStart hits sqlite3.OperationalError within <= 2.0s total wait budget."""
    arg_resolved, arg_norm = _norm_profile(arg_profile)
    env_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if env_dir:
        try:
            actual_resolved, actual_norm = _norm_profile(env_dir)
        except (OSError, ValueError):
            actual_resolved, actual_norm = arg_resolved, arg_norm
    else:
        actual_resolved, actual_norm = arg_resolved, arg_norm

    projects_dir = actual_resolved / "projects"
    if not transcript.resolve().is_relative_to(projects_dir.resolve()):
        return 0, None, None, None
    if not _settings_has_our_hook(actual_resolved / "settings.json"):
        return 0, None, None, None
    if not os.path.isfile(_fs_path(_state_dir(root) / "profiles.sqlite3")):
        return 0, None, None, None

    ro_authorized = None
    ro_can_continue = False
    if read_blocked:
        if deadline is None:
            rem_budget = 0.03
        else:
            rem_left = deadline - time.monotonic()
            rem_budget = min(0.03, max(0.02, rem_left)) if rem_left >= 0.05 else 0.0
    else:
        rem_budget = 0.08 if deadline is None else max(0.02, min(0.08, deadline - time.monotonic()))
    try:
        ro = _profile_db(root, write=False, timeout=rem_budget)
        if ro is not None:
            with closing(ro):
                row = ro.execute("SELECT enabled FROM opted_profiles WHERE norm_home=?", (actual_norm,)).fetchone()
                if row and row[0]:
                    ro_authorized = True
                elif actual_norm != arg_norm:
                    tail = _pending_reg_can_auto_continue_in_db(ro, arg_norm, actual_resolved, actual_norm)
                    if tail is not None:
                        ro_authorized = False
                        ro_can_continue = True
                    else:
                        ro_authorized = False
                else:
                    ro_authorized = False
    except sqlite3.OperationalError:
        ro_authorized = None

    if ro_authorized is False and not ro_can_continue:
        return 0, None, None, None

    from src.adapters import official_channel
    host = official_channel._own_host("claude") or {}
    pid, birth = host.get("engine_pid"), host.get("engine_start")
    pulse_key = _pulse_key(actual_norm, session)
    pulse = _state_dir(root) / (pulse_key + ".pulse")
    watch_emitted = ro_authorized is True
    if not _stage_pending_registration(
        root, session=session, arg_profile=arg_resolved, actual_profile=actual_resolved,
        transcript_path=transcript, pulse_key=pulse_key, pid=pid, birth=birth, watch_emitted=watch_emitted,
    ):
        return 0, None, None, None
    _record_hook_diagnostic(root, "sync_session_start_lock_timeout_staged", pulse_key[:16])
    if watch_emitted:
        return 0, {"hookSpecificOutput": {"hookEventName": "SessionStart", "watchPaths": [str(pulse)]}}, None, None
    return 0, None, None, None


def _run_hook_internal(root, profile, payload, *, check_backlog=False, defer_commit=False, wait_mail=False,
                       wait_poll=None, deferred=None):
    """P1 (1): dispatch one hook call and leave one bounded diagnostic line plus 'last event seen' for it.

    P4 (3, 4): with a deferred list (cli_main), the observations are handed back to run after the hook's output
    has been printed and flushed; they also write one row to claude_hook_diag (outcome per call)."""
    ctx = {}
    code = 0
    result = None
    event = payload.get("hook_event_name") if isinstance(payload, dict) else None
    from src.adapters import claude_hook_diag
    claude_hook_diag.begin()
    try:
        result = _dispatch_hook(root, profile, payload, check_backlog=check_backlog, defer_commit=defer_commit,
                                wait_mail=wait_mail, wait_poll=wait_poll, ctx=ctx)
        code = result[0]
        if result[1] and not check_backlog and not wait_mail and event in ("SessionStart", "CwdChanged"):
            from src.adapters import claude_hook_state
            watched = claude_hook_state.pulse_key_of_watch(result[1])
            if watched:
                start = event == "SessionStart"
                ctx.update(pk=watched, watch={
                    "cwd": payload.get("cwd") if start else (payload.get("new_cwd") or payload.get("cwd")),
                    "transcript": payload.get("transcript_path") if start else None,
                    "session": payload.get("session_id"),
                    "version": claude_hook_state.engine_version() if start else None})
        return result
    except Exception as exc:
        ctx["error"] = type(exc).__name__
        raise
    finally:
        mode = ("wait" if wait_mail else "backlog" if check_backlog else
                "async" if event == "FileChanged" else "sync")
        watch = bool(result and result[1])

        def note(reminded=None, _code=code):
            try:
                from src.adapters import claude_hook_state
                claude_hook_state.note_invocation(root, payload, ctx, _code, mode=mode)
            except Exception:
                pass
            if reminded is None:
                reminded = bool(_code == 2 and result and result[2])
            claude_hook_diag.record_call(root, payload, ctx, _code, mode=mode, reminded=reminded, watch=watch)

        if deferred is not None:
            deferred.append(note)
        else:
            note()


def _dispatch_hook(root, profile, payload, *, check_backlog=False, defer_commit=False, wait_mail=False,
                   wait_poll=None, ctx=None):
    ctx = {} if ctx is None else ctx
    hook_t0 = time.monotonic()
    if not isinstance(payload, dict):
        return 0, None, None, None
    session = payload.get("session_id")
    if not isinstance(session, str) or str(UUID(session)) != session or payload.get("agent_id"):
        return 0, None, None, None
    raw_transcript = payload.get("transcript_path", "")
    if not isinstance(raw_transcript, str) or not raw_transcript:
        return 0, None, None, None
    transcript = Path(raw_transcript)
    if not transcript.is_absolute() or transcript.name != session + ".jsonl":
        return 0, None, None, None

    event = payload.get("hook_event_name")
    if wait_mail:
        # P1 (3): resident wait hook; its reminder is committed before it is returned for printing.
        from src.adapters import claude_wake_waiter
        options = {"poll": wait_poll} if wait_poll else {}
        w_code, w_reminder, w_post = claude_wake_waiter.run(root, profile, payload, ctx=ctx, **options)
        if w_code == 2 and w_reminder:
            if defer_commit:
                return 2, None, w_reminder, w_post
            if w_post:
                w_post()
            return 2, None, w_reminder, None
        return 0, None, None, None
    if event == "CwdChanged" and not check_backlog:
        # P1 (2, option A): synchronous re-supply of the same .pulse after a persistent cd; read-only, silent on error.
        from src.adapters import claude_hook_state
        watched, output = claude_hook_state.cwd_watch_output(root, profile, session, transcript)
        if output is not None:
            ctx["pk"] = watched
        return 0, output, None, None
    is_sync_start = (event == "SessionStart" and not check_backlog)
    sync_deadline = hook_t0 + (SYNC_HOOK_BUDGET_SECONDS - 0.15)
    maint_deadline = hook_t0 + ASYNC_MAINT_WINDOW_SECONDS
    hard_deadline = hook_t0 + ASYNC_HARD_DEADLINE_SECONDS

    if is_sync_start:
        resolve_timeout = max(0.05, min(0.35, sync_deadline - time.monotonic()))
    elif check_backlog:
        resolve_timeout = max(0.05, min(0.8, maint_deadline - time.monotonic()))
    else:
        resolve_timeout = 1.5

    try:
        resolved_info = _resolve_hook_profile(
            root, profile, transcript, db_timeout=resolve_timeout,
            allow_vanished_tail=(event in ("FileChanged", "CwdChanged") or check_backlog),
        )
    except sqlite3.OperationalError:
        if is_sync_start:
            return _handle_sync_session_start_lock_timeout(
                root, profile, session, transcript, deadline=sync_deadline, read_blocked=True
            )
        raise
    if resolved_info is None:
        return 0, None, None, None
    resolved_profile, norm_home, scope = resolved_info

    pulse_key = _pulse_key(norm_home, session)
    pulse = _state_dir(root) / (pulse_key + ".pulse")
    ctx["pk"] = pulse_key

    if check_backlog:
        if event == "CwdChanged":
            # P1 (A+): mail that arrived while the watch was down; new rows only, claim committed before printing.
            reminder, commit_fn = _collect(root, session, norm_home, scope, pulse_key, check_backlog=False,
                                           defer_commit=True, deadline=hard_deadline, route="cwd-backlog")
            info = commit_fn() if reminder else None
            if isinstance(info, dict) and info.get("ok"):
                ctx["matched"] = True
                return 2, None, reminder, ((lambda: None) if defer_commit else None)
            return 0, None, None, None
        if event == "SessionStart":
            # v1.3-C5: bounded pre-claim maintenance window (elapsed <= 2.5s); ZERO work after Phase-2 commit!
            if time.monotonic() < maint_deadline:
                try:
                    _flush_pending_registrations(
                        root, timeout=min(0.25, max(0.05, maint_deadline - time.monotonic())), allow_auto_continue=True
                    )
                except Exception:
                    pass
            if time.monotonic() < maint_deadline:
                try:
                    _sweep_orphan_pulses_and_r6_rehomed(root, deadline=maint_deadline, timeout=0.25)
                except Exception:
                    pass
            if time.monotonic() < maint_deadline:
                try:
                    from src.runtime import wake_recovery
                    wake_recovery.deliver_parked_notices_for_session(
                        root, session, timeout=0.25, deadline=maint_deadline
                    )
                except Exception:
                    pass
            if time.monotonic() >= hard_deadline:
                return 0, None, None, None
            if defer_commit:
                reminder, commit_fn = _collect(
                    root, session, norm_home, scope, pulse_key,
                    check_backlog=True, source=payload.get("source"), defer_commit=True, deadline=hard_deadline,
                    route="startup-backlog",
                )
                if reminder:
                    return 2, None, reminder, commit_fn
            else:
                reminder = _collect(
                    root, session, norm_home, scope, pulse_key,
                    check_backlog=True, source=payload.get("source"), defer_commit=False, deadline=hard_deadline,
                    route="startup-backlog",
                )
                if reminder:
                    return 2, None, reminder, None
        return 0, None, None, None

    if event == "SessionStart":
        from src.adapters import official_channel
        host = official_channel._own_host("claude") or {}
        pid, birth = host.get("engine_pid"), host.get("engine_start")
        _ensure_pulse_with_utime(pulse)
        now = time.time()
        pulses_to_clean = []
        try:
            rem_merge = max(0.05, min(0.2, sync_deadline - time.monotonic()))
            if rem_merge > 0.05:
                _flush_pending_registrations(root, timeout=rem_merge, allow_auto_continue=True)
            rem_write = max(0.05, min(0.45, sync_deadline - time.monotonic()))
            with closing(_profile_db(root, write=True, timeout=rem_write)) as wdb, wdb:
                wdb.execute("BEGIN IMMEDIATE")
                if pid is not None and birth is not None:
                    wdb.execute("UPDATE registrations SET pid=NULL, birth=NULL "
                                "WHERE pid=? AND birth=? AND (session<>? OR norm_home<>?)",
                                (pid, birth, session, norm_home))
                other_rows = wdb.execute(
                    "SELECT r.norm_home, p.raw_home, r.pulse_key, r.pid, r.birth "
                    "FROM registrations r JOIN opted_profiles p ON p.norm_home = r.norm_home "
                    "WHERE r.session = ? AND r.norm_home <> ?",
                    (session, norm_home),
                ).fetchall()
                cand_pks = []
                for other_norm, other_raw, other_pk, other_pid, other_birth in other_rows:
                    if _dir_is_missing(other_raw) or _engine_state(other_pid, other_birth) == "exited":
                        wdb.execute("DELETE FROM registrations WHERE session=? AND norm_home=?", (session, other_norm))
                        cand_pks.append(other_pk)
                wdb.execute(
                    "INSERT INTO registrations(session, norm_home, pulse_key, pid, birth, updated_at) "
                    "VALUES (?,?,?,?,?,?) ON CONFLICT(session, norm_home) DO UPDATE SET "
                    "pulse_key=excluded.pulse_key, pid=excluded.pid, birth=excluded.birth, updated_at=excluded.updated_at",
                    (session, norm_home, pulse_key, pid, birth, now),
                )
                if cand_pks:
                    pulses_to_clean = _unlink_unreferenced_pulses(root, wdb, cand_pks)
        except sqlite3.OperationalError:
            return _handle_sync_session_start_lock_timeout(root, profile, session, transcript, deadline=sync_deadline)
        # v1.3-C4: post-commit confirm .pulse exists and refresh mtime via os.utime
        _ensure_pulse_with_utime(pulse)
        if pulses_to_clean:
            _remove_pulse_files(root, [p for p in pulses_to_clean if p != pulse_key])
        return 0, {"hookSpecificOutput": {"hookEventName": "SessionStart", "watchPaths": [str(pulse)]}}, None, None

    if event == "FileChanged" and payload.get("event") in {"add", "change"}:
        raw_changed = payload.get("file_path", "")
        if isinstance(raw_changed, str) and raw_changed:
            changed = Path(raw_changed)
            if changed.is_absolute():
                valid_homes = {norm_home} | confirmed_move_ancestors(root, norm_home)
                allowed_pulses = {
                    os.path.normcase(str((_state_dir(root) / (_pulse_key(h, session) + ".pulse")).resolve()))
                    for h in valid_homes
                }
                if os.path.normcase(str(changed.resolve())) in allowed_pulses:
                    ctx["matched"] = True
                    if defer_commit:
                        reminder, commit_fn = _collect(
                            root, session, norm_home, scope, pulse_key, check_backlog=False, defer_commit=True,
                            route="file-changed",
                        )
                        if reminder:
                            return 2, None, reminder, commit_fn
                    else:
                        reminder = _collect(root, session, norm_home, scope, pulse_key, route="file-changed")
                        if reminder:
                            return 2, None, reminder, None
    return 0, None, None, None


def run_hook(root, profile, payload, *, check_backlog=False):
    code, output, error, _ = _run_hook_internal(root, profile, payload, check_backlog=check_backlog, defer_commit=False)
    return code, output, error


def cli_main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    is_admin_cli = any(arg in {"--enable", "--disable"} for arg in args)
    parser = argparse.ArgumentParser() if is_admin_cli else _HookParser(allow_abbrev=False)
    parser.add_argument(HOOK_MARKER, action="store_true")
    parser.add_argument("--enable", action="store_true")
    parser.add_argument("--disable", action="store_true")
    parser.add_argument("--check-backlog", action="store_true")
    parser.add_argument("--wait-mail", action="store_true")
    parser.add_argument("--wait-poll", type=float, default=None)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    if is_admin_cli:
        options = parser.parse_args(args)
        if options.enable and options.disable:
            return 2
        print(json.dumps(configure_profile(options.root.resolve(), options.profile, enable=options.enable)))
        return 0
    real_stderr = sys.stderr
    reminded = False
    code = 0
    commit_fn = None
    deferred = []  # P4 (3): observations run after the output below is printed and flushed
    try:
        with redirect_stderr(io.StringIO()):
            options, _ = parser.parse_known_args(args)
            raw = sys.stdin.buffer.read(65537)
            if len(raw) > 65536:
                return 0
            code, output, error, commit_fn = _run_hook_internal(
                options.root.resolve(), options.profile, json.loads(raw),
                check_backlog=options.check_backlog, defer_commit=True,
                wait_mail=options.wait_mail, wait_poll=options.wait_poll, deferred=deferred,
            )
        if output is not None:
            print(json.dumps(output), flush=True)
        if code == 2 and error:
            print(error, file=real_stderr, flush=True)
            reminded = True
            if commit_fn is not None:
                try:
                    commit_fn()
                except sqlite3.Error:
                    pass
    except SystemExit:
        return 0
    except (ImportError, KeyError, TypeError, ValueError, AttributeError, OSError, sqlite3.Error):
        return 0
    finally:
        for note in deferred:
            try:
                with redirect_stderr(io.StringIO()):
                    note(reminded)
            except BaseException:
                pass
    return 2 if (code == 2 and reminded) else 0


if __name__ == "__main__":
    raise SystemExit(cli_main())
