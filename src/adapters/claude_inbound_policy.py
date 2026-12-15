"""Graded inbound policy for Claude's native pipe route (P2; user 23b #203-#205, D127-D131).

Grading: the pipe only ever carries xdev's fixed-format new-mail notice (who sent it, subject, letter ID, how to read
it). That is the lowest grade, a note; the letter body is never injected and is read with msg read as data, and any
action a letter asks for is judged by the recipient under its own rules.

Claude engines from 2.1.331 hold a cross-session message whose sender asserts no permission mode when the receiving
session bypasses permission prompts (cause no-mode-asserted), unless the effective "crossSessionInbound" setting is
"accept". xdev never asserts a permission mode for a sender. Instead, the Claude reception enroller (the manual
--enable-claude-hook / --disable-claude-hook and the install-time registry) records the profile's own top-level
crossSessionInbound (absent / hold / refuse / accept), sets it to "accept" with the style-preserving settings writer
touching no other key, and restores that exact previous state on un-enrollment. Consent is the user's authorization
of the xdev installation; there is no per-session or per-chat approval. A managed (organization) or repository
setting that forces hold/refuse is recorded and reported, never fought.

Also here, read-only: the engine's effective-setting order, the target session's permission mode from its own
transcript, and the engine's own debug-log record of a held, refused or expired cross-session message.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time


SETTING = "crossSessionInbound"
VALUES = ("accept", "hold", "refuse")
STATES = ("absent", "accept", "hold", "refuse")
_RANK = {"accept": 0, "hold": 1, "refuse": 2}
SETTINGS_MAX = 1_048_576
TRANSCRIPT_TAIL = 1_048_576
DEBUG_TAIL = 4 * 1_048_576
BYPASS_MODES = frozenset({"bypassPermissions"})
PROMPTING_MODES = frozenset({"default", "acceptEdits", "plan"})
MANAGED_DIRS = None  # None: the engine's own per-platform managed-settings folder (2.1.331 bundle strings)
POLICY_KEY = r"SOFTWARE\Policies\ClaudeCode"  # value "Settings", HKLM and HKCU (2.1.331 bundle strings)
MARKER_PREFIX = "[xdev external AI notice wake-xdev-"
HOLD_CAUSES = ("explicit-setting", "managed-setting", "repo-setting", "invalid-setting", "refuse-setting",
               "no-mode-asserted", "mode-mismatch", "mode-unknown", "bypass-default", "permission-mode-unverified")
ENGINE_RECORDS = ("held", "refused", "expired")
REMEDIES = ("enable_xdev_reception", "organization_or_repository_policy")
RECORD_DDL = ("CREATE TABLE IF NOT EXISTS claude_inbound_settings (norm_home TEXT PRIMARY KEY, previous TEXT NOT NULL, "
              "applied TEXT, managed TEXT, recorded_at REAL NOT NULL, restored_at REAL)")
_CAUSE = re.compile(r"cause=([a-z][a-z-]{0,40})")
REMEDY_TEXT = {
    "enable_xdev_reception": (
        "Enable xdev reception for this Claude profile on the receiving device (xdev ai --enable-claude-hook "
        "--claude-home <profile>): it records the profile's crossSessionInbound and sets it to accept for xdev's "
        "fixed-format notes only; --disable-claude-hook restores the exact previous value. Keep this letter ID."),
    "organization_or_repository_policy": (
        "An organization (managed) or repository setting holds cross-session notes for this chat; xdev does not "
        "override it. Letters still reach the chat through its file hook (--queue) or its next start."),
}


# ---------------------------------------------------------------- bounded, read-only settings readers

def _regular(path, maximum):
    info = os.lstat(path)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400
            or info.st_size > maximum):
        raise ValueError("Settings file is not a bounded ordinary file")
    return info


def _read_object(path):
    """(present, dict-or-None): None means present but not a readable JSON object."""
    try:
        _regular(path, SETTINGS_MAX)
        data = json.loads(Path(path).read_bytes().decode("utf-8-sig") or "{}")
    except FileNotFoundError:
        return False, None
    except (OSError, ValueError, UnicodeError):
        return True, None
    return True, data if isinstance(data, dict) else None


def _value(data):
    value = data.get(SETTING) if isinstance(data, dict) else None
    return value if value in VALUES else None


def user_state(home):
    """The profile's own top-level value: absent / accept / hold / refuse / invalid (unreadable or unknown value)."""
    present, data = _read_object(Path(home) / "settings.json")
    if not present:
        return "absent"
    if data is None:
        return "invalid"
    if SETTING not in data:
        return "absent"
    return _value(data) or "invalid"


def _managed_dirs():
    if MANAGED_DIRS is not None:
        return [Path(p) for p in MANAGED_DIRS]
    if os.name == "nt":
        return [Path(r"C:\Program Files\ClaudeCode")]
    if sys.platform == "darwin":
        return [Path("/Library/Application Support/ClaudeCode")]
    return [Path("/etc/claude-code")]


def _registry_settings():
    if os.name != "nt":
        return []
    import winreg
    found = []
    for hive, label in ((winreg.HKEY_LOCAL_MACHINE, "HKLM"), (winreg.HKEY_CURRENT_USER, "HKCU")):
        try:
            with winreg.OpenKey(hive, POLICY_KEY) as key:
                value, kind = winreg.QueryValueEx(key, "Settings")
        except OSError:
            continue
        if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not isinstance(value, str) or len(value) > SETTINGS_MAX:
            continue
        try:
            data = json.loads(value)
        except ValueError:
            continue
        if isinstance(data, dict):
            found.append((label, data))
    return found


def managed_value():
    """(value, source) from the first managed source that sets it, or (None, None). Read-only."""
    for label, data in _registry_settings():
        if _value(data):
            return _value(data), "registry_" + label
    for directory in _managed_dirs():
        files = [directory / "managed-settings.json"]
        folder = directory / "managed-settings.d"
        try:
            if folder.is_dir() and not folder.is_symlink():
                files += sorted(folder.glob("*.json"))[:64]
        except OSError:
            pass
        for path in files:
            present, data = _read_object(path)
            if present and _value(data):
                return _value(data), "managed_settings_file"
    return None, None


def _repo_values(cwd):
    if not isinstance(cwd, str) or not cwd or len(cwd) > 4096 or "\x00" in cwd:
        return []
    base = Path(cwd) / ".claude"
    values = []
    for name in ("settings.local.json", "settings.json"):
        present, data = _read_object(base / name)
        if present and _value(data):
            values.append(_value(data))
    return values


def effective(home, cwd=None):
    """The engine's order (2.1.331 @355441176): managed, launch flags, user first-with-value; local/project
    settings only when stricter; an unreadable user file never weakens below hold."""
    value, decided = managed_value()[0], None
    if value:
        decided = "policySettings"
    user = user_state(home)
    if value is None and user in VALUES:
        value, decided = user, "userSettings"
    for repo in _repo_values(cwd):
        if _RANK[repo] > _RANK[value or "accept"]:
            value, decided = repo, "repoSettings"
        elif repo != "accept" and value is not None and _RANK[repo] == _RANK[value] and decided != "policySettings":
            decided = "repoSettings"
    if _RANK[value or "accept"] < _RANK["hold"] and user == "invalid":
        value, decided = "hold", "invalidSetting"
    return {"value": value, "decided_by": decided, "user": user,
            "unobserved": ["flagSettings", "remoteManagedSettings"]}


# ---------------------------------------------------------------- the target session's permission mode (hint)

def target_mode(transcripts):
    """Latest permission mode recorded in the chat's own transcript (bounded tail), or None."""
    for path in transcripts or ():
        try:
            info = _regular(path, 1 << 40)
            with open(path, "rb") as stream:
                if info.st_size > TRANSCRIPT_TAIL:
                    stream.seek(info.st_size - TRANSCRIPT_TAIL)
                    stream.readline()
                lines = stream.read().splitlines()
        except (OSError, ValueError):
            continue
        for line in reversed(lines):
            if b"ermission" not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            mode = row.get("permissionMode") if isinstance(row, dict) else None
            if isinstance(mode, str) and 0 < len(mode) <= 64:
                return mode
    return None


def _remedy(decided_by):
    return ("organization_or_repository_policy" if decided_by in ("policySettings", "repoSettings")
            else "enable_xdev_reception")


def pre_write(home, *, cwd=None, transcripts=()):
    """Before any pipe write. write=False with the engine's cause when the notice would be held or refused."""
    eff = effective(home, cwd)
    mode = target_mode(transcripts)
    view = {"effective": eff["value"] or "unset", "decided_by": eff["decided_by"] or "engine_default",
            "target_mode": mode if mode in BYPASS_MODES | PROMPTING_MODES else ("other" if mode else "unverified"),
            "unobserved": eff["unobserved"]}
    value = eff["value"]
    if value == "accept":
        return {**view, "write": True}
    if value in ("hold", "refuse"):
        cause = "refuse-setting" if value == "refuse" else {
            "policySettings": "managed-setting", "repoSettings": "repo-setting",
            "invalidSetting": "invalid-setting"}.get(eff["decided_by"], "explicit-setting")
        return {**view, "write": False, "cause": cause, "remedy": _remedy(eff["decided_by"])}
    if mode in PROMPTING_MODES:
        return {**view, "write": True}
    cause = "no-mode-asserted" if mode in BYPASS_MODES else "permission-mode-unverified"
    return {**view, "write": False, "cause": cause, "remedy": "enable_xdev_reception"}


# ---------------------------------------------------------------- the engine's own record of a held message

def engine_record(home, session, notice_id):
    """Read-only: the engine's debug log (<config>/debug/<session>.txt, rotated .1.txt) names our notice by its
    first 60 characters; report held (with cause), refused or expired, else not_found and whether a log exists."""
    tag = notice_id[len("wake-xdev-"):][:20] if isinstance(notice_id, str) and notice_id.startswith("wake-xdev-") else ""
    if len(tag) != 20:
        return {"engine_record": "not_found", "engine_debug_log": "unverified"}
    needle = (MARKER_PREFIX + tag).encode("utf-8")
    found_log, record = False, None
    for name in (f"{session}.1.txt", f"{session}.txt"):  # older rotated file first; later lines win
        path = Path(home) / "debug" / name
        try:
            info = _regular(path, 1 << 40)
            found_log = True
            with open(path, "rb") as stream:
                if info.st_size > DEBUG_TAIL:
                    stream.seek(info.st_size - DEBUG_TAIL)
                    stream.readline()
                data = stream.read()
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            continue
        for line in data.splitlines():
            if needle not in line or b"[cross-session-inbound]" not in line:
                continue
            text = line.decode("utf-8", "replace")
            if "held inbound peer message" in text:
                match = _CAUSE.search(text)
                cause = match.group(1) if match and match.group(1) in HOLD_CAUSES else "unrecognized"
                record = {"engine_record": "held", "cause": cause}
            elif "refused" in text:
                record = {"engine_record": "refused", "cause": "refuse-setting" if "crossSessionInbound=refuse" in text
                          else "engine_refused"}
            elif "expired" in text:
                record = {"engine_record": "expired"}
    if record:
        return {**record, "source": "engine_debug_log"}
    return {"engine_record": "not_found", "engine_debug_log": "present" if found_log else "absent"}


# ---------------------------------------------------------------- enrollment record and exact restore

def _record_db(root):
    from src.adapters import claude_file_hook
    db = claude_file_hook._profile_db(root, write=True)
    try:
        with db:
            db.execute(RECORD_DDL)
    except BaseException:
        db.close()
        raise
    return db


def _own_or_inherited(db, norm_home):
    """This profile's record, or the nearest copy/move ancestor's (a copied settings.json carries its value)."""
    row = db.execute("SELECT previous, applied, managed, restored_at FROM claude_inbound_settings WHERE norm_home=?",
                     (norm_home,)).fetchone()
    if row and row[3] is None:
        return {"previous": row[0], "applied": row[1], "managed": row[2], "own": True}
    cols = {r[1] for r in db.execute("PRAGMA table_info(opted_profiles)").fetchall()}
    if "migrated_from" not in cols:
        return None
    current, seen = norm_home, {norm_home}
    for _ in range(16):
        parent = db.execute("SELECT migrated_from FROM opted_profiles WHERE norm_home=?", (current,)).fetchone()
        if not parent or not parent[0] or parent[0] in seen:
            return None
        current = parent[0]
        seen.add(current)
        row = db.execute("SELECT previous, applied, managed FROM claude_inbound_settings WHERE norm_home=?",
                         (current,)).fetchone()
        if row:
            return {"previous": row[0], "applied": row[1], "managed": row[2], "own": False}
    return None


def _write_value(settings_path, value):
    """Set or remove only the top-level key, keeping every other key, its order and the file's formatting."""
    from src.adapters import claude_file_hook
    exists = settings_path.exists()
    raw = b""
    if exists:
        _regular(settings_path, SETTINGS_MAX)
        raw = settings_path.read_bytes()
        data = json.loads(raw.decode("utf-8-sig") or "{}")
        if not isinstance(data, dict):
            raise ValueError("Claude settings.json must contain a JSON object")
    else:
        data = {}
    if value is None:
        if SETTING not in data:
            return False
        data.pop(SETTING)
    else:
        if data.get(SETTING) == value:
            return False
        data[SETTING] = value
    style = claude_file_hook._detect_json_style(raw, data) if exists else claude_file_hook._default_json_style()
    claude_file_hook._atomic_write_json_styled(settings_path, data, style)
    return True


def enroll(root, profile, norm_home):
    """Record the previous state once and set accept, unless an organization setting forces hold or refuse."""
    settings_path = Path(profile) / "settings.json"
    current = user_state(profile)
    if current == "invalid":
        return {"setting": SETTING, "status": "settings_unreadable", "changed": False}
    managed, source = managed_value()
    now = time.time()
    with closing(_record_db(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        known = _own_or_inherited(db, norm_home)
        if known and (known["own"] or current == known["applied"]):
            previous = known["previous"]
        else:
            previous = current
        forced = managed in ("hold", "refuse")
        applied = None if forced else "accept"
        db.execute("INSERT OR REPLACE INTO claude_inbound_settings VALUES (?,?,?,?,?,NULL)",
                   (norm_home, previous, applied, f"{managed}:{source}" if managed else None, now))
    if forced:
        return {"setting": SETTING, "status": "held_by_managed_setting", "previous": previous, "now": current,
                "managed": managed, "changed": False}
    changed = _write_value(settings_path, "accept")
    return {"setting": SETTING, "status": "accepted", "previous": previous, "now": "accept", "changed": changed,
            **({"managed": managed} if managed else {})}


def restore(root, profile, norm_home):
    """Put back the exact recorded previous state (remove the key if it was absent). A value the user changed
    after enrollment is left as it is and reported."""
    from src.adapters import claude_file_hook
    try:
        probe = claude_file_hook._profile_db(root, write=False)
        if probe is None:
            return {"setting": SETTING, "status": "not_recorded", "changed": False}
        with closing(probe):
            if not probe.execute("SELECT 1 FROM sqlite_master WHERE name='claude_inbound_settings'").fetchone():
                return {"setting": SETTING, "status": "not_recorded", "changed": False}
    except (OSError, ValueError, sqlite3.Error):
        return {"setting": SETTING, "status": "not_recorded", "changed": False}
    with closing(_record_db(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        known = _own_or_inherited(db, norm_home)
        if not known:
            return {"setting": SETTING, "status": "not_recorded", "changed": False}
        current = user_state(profile)
        if known["applied"] is None:
            status, changed = "nothing_applied", False
        elif current != known["applied"]:
            status, changed = "user_changed_since", False
        else:
            target = None if known["previous"] == "absent" else known["previous"]
            changed = _write_value(Path(profile) / "settings.json", target)
            status = "restored"
        db.execute("INSERT OR REPLACE INTO claude_inbound_settings VALUES (?,?,?,?,?,?)",
                   (norm_home, known["previous"], known["applied"], known["managed"], time.time(), time.time()))
    return {"setting": SETTING, "status": status, "previous": known["previous"], "now": user_state(profile),
            "changed": changed}


def describe(root, profile, norm_home):
    """Read-only status for install results and checks: previous, current and any organization override."""
    managed, _ = managed_value()
    view = {"setting": SETTING, "now": user_state(profile), **({"managed": managed} if managed else {})}
    try:
        from src.adapters import claude_file_hook
        db = claude_file_hook._profile_db(root, write=False)
        if db is not None:
            with closing(db):
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='claude_inbound_settings'").fetchone():
                    known = _own_or_inherited(db, norm_home)
                    if known:
                        view["previous"] = known["previous"]
                        view["enrolled"] = known["applied"] is not None
    except (OSError, ValueError, sqlite3.Error):
        view["record"] = "unverified"
    return view


RECEPTION_STEP = {
    "client": "claude",
    "name": "claude_cross_session_inbound",
    "scope": "notes_only_reversible_recorded",
    "check": describe,
    "enroll": enroll,
    "restore": restore,
}
