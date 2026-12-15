"""Optional local association between a verified SessionStart and its wrapper's Claude root."""

from contextlib import closing
import hmac
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import sqlite3
import stat

from src.adapters import official_channel
from src.runtime import transport


def valid_scope(value):
    return value == "local-default" or (isinstance(value, str) and re.fullmatch(r"profile-[0-9a-f]{24}", value) is not None)


def _scope(salt, name):
    if len(salt) != 32:
        raise ValueError("Invalid profile store")
    if Path(name) == Path.home() / ".claude":
        return "local-default"
    return "profile-" + hmac.digest(salt, os.fsencode(name), "sha256").hex()[:24]


def _enabled(root):
    return transport.config(root).get("claude_profile_registration") is True


def _local_path(raw):
    if not isinstance(raw, str) or not raw or raw.startswith(("//", "\\\\")):
        raise ValueError("Expected a local profile path")
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Expected an absolute local profile path")
    if os.name == "nt":
        import ctypes
        if (len(path.drive) != 2 or any(":" in part for part in path.parts[1:])
                or ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) not in {2, 3, 6}):
            raise ValueError("Expected a local drive")
    for item in (*reversed(path.parents), path):
        try:
            info = item.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Linked profile paths are not verified")
    return path


def _native_record(home, session, host, process):
    record = _local_path(str(home / "sessions" / f"{host['engine_pid']}.json"))
    if record.lstat().st_nlink != 1:
        return False
    metadata = official_channel._read(record, 32768)
    return (type(metadata.get("pid")) is int and metadata["pid"] == host["engine_pid"]
            and metadata.get("sessionId") == session and metadata.get("pidDomain") == process["pid_domain"]
            and metadata.get("procStartFt", metadata.get("procStart")) == host["engine_start"])


def _live_host(host):
    process = official_channel._process(host["engine_pid"])
    if (process and process.get("same_user") is True and process.get("start") == host["engine_start"]
            and PureWindowsPath(process.get("image", "")).name.lower() == "claude.exe"):
        return process
    return None


def _store(root):
    path = _local_path(str(Path(root) / "state/official-channels/claude/bindings/profiles.sqlite3"))
    for item in (path, *(path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm"))):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise ValueError("Profile associations require ordinary private files")
    return path


def register_from_hook(root, payload):
    """Called only by the installed SessionStart hook. No profile path leaves this process in its result."""
    if not _enabled(root) or not isinstance(payload, dict) or payload.get("hook_event_name") != "SessionStart":
        return False
    session = official_channel._session(payload.get("session_id"))
    host = official_channel._own_host("claude")
    if not host:
        return False
    binding = official_channel.current_binding(root, "claude", host=host, strict=True)
    if not binding or binding["session"] != session:
        return False
    # The environment narrows the lookup. The hook's transcript and the runtime's own
    # metadata must independently identify that root. The transcript is never opened.
    if not os.environ.get("CLAUDE_CONFIG_DIR") or not payload.get("transcript_path"):
        return False
    home = _local_path(os.environ["CLAUDE_CONFIG_DIR"])
    trace = _local_path(payload["transcript_path"])
    if (len(trace.parents) < 3 or trace.parents[2] != home or trace.parents[1].name != "projects"
            or trace.name != session + ".jsonl"):
        return False
    process = _live_host(host)
    if not process or not _native_record(home, session, host, process):
        return False
    # register_hook already created and protected this private directory.
    path = _store(root)
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS profiles(session TEXT, pid INTEGER, birth TEXT, home TEXT,
                      PRIMARY KEY(session,pid,birth,home))""")
        db.execute("CREATE TABLE IF NOT EXISTS profile_namespace(id INTEGER PRIMARY KEY CHECK(id=1), salt BLOB NOT NULL)")
        db.execute("INSERT OR IGNORE INTO profile_namespace VALUES(1,?)", (secrets.token_bytes(32),))
        db.execute("INSERT OR IGNORE INTO profiles VALUES(?,?,?,?)",
                   (session, host["engine_pid"], host["engine_start"], os.path.normcase(str(home))))
    return True


def _file_version(image):
    """Read the fixed Windows file-version resource for the already verified local engine."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    try:
        executable = _local_path(image)
        if executable.name.lower() != "claude.exe":
            return None
        version = ctypes.WinDLL("version", winmode=0x800)  # System32
        version.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        version.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID]
        version.VerQueryValueW.argtypes = [wintypes.LPCVOID, wintypes.LPCWSTR,
                                          ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.UINT)]
        size = version.GetFileVersionInfoSizeW(str(executable), None)
        if not 0 < size <= 1024 * 1024:
            return None
        data = ctypes.create_string_buffer(size)
        value, length = wintypes.LPVOID(), wintypes.UINT()
        if not version.GetFileVersionInfoW(str(executable), 0, size, data):
            return None
        if not version.VerQueryValueW(data, "\\", ctypes.byref(value), ctypes.byref(length)) or length.value < 52:
            return None
        fixed = ctypes.cast(value, ctypes.POINTER(wintypes.DWORD))
        if fixed[0] != 0xFEEF04BD:
            return None
        ms, ls = fixed[2], fixed[3]
        parts = [ms >> 16, ms & 65535, ls >> 16]
        if ls & 65535:
            parts.append(ls & 65535)
        return ".".join(map(str, parts))
    except (OSError, ValueError, TypeError):
        return None


def lookup(root, session, *, inspect_version=False):
    """Return an internal root hint only while both the native record and unambiguous hook still agree."""
    if root is None or not _enabled(root):
        return None
    try:
        path = _store(root)
        if not path.is_file():
            return None
        active = []
        image = None
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            for pid, birth, name in db.execute("SELECT pid,birth,home FROM profiles WHERE session=?", (session,)):
                host = {"engine_pid": pid, "engine_start": birth}
                process = _live_host(host)
                if not process:
                    continue
                binding = official_channel.current_binding(root, "claude", host=host, strict=True)
                home = _local_path(name)
                if not binding or binding["session"] != session or not _native_record(home, session, host, process):
                    return {"reason": "receiver_root_unverified"}
                salt = db.execute("SELECT salt FROM profile_namespace WHERE id=1").fetchone()
                if not salt or not isinstance(salt[0], bytes):
                    return {"reason": "receiver_root_unverified"}
                active.append({"home": home, "scope": _scope(salt[0], name), **host})
                image = process.get("image")
        if len(active) > 1:
            return {"reason": "ambiguous_live_registration"}
        if active and inspect_version and image:
            version = _file_version(image)
            if version:
                active[0]["host_version"] = version
        return active[0] if active else None
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return {"reason": "receiver_root_unverified"}
