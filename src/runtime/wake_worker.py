"""Run due native wake recoveries on the recipient host while it has pending work."""

from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Thread
import time
from uuid import uuid4


ROUTES = ("local", "ssh-mail", "relay", "sqs")
LEASE_SECONDS = 180
POLL_SECONDS = 5


def _db(root):
    return sqlite3.connect((root / "state/wake-recovery.sqlite3").resolve().as_uri() + "?mode=rw",
                           uri=True, timeout=5)


def _process_birth(pid):
    """Return a stable identity, an empty string for a dead/foreign PID, or None if unknown."""
    if not isinstance(pid, int) or not 0 < pid <= 0xFFFFFFFF:
        return ""
    if sys.platform == "win32":
        from src.adapters.claude import _process
        identity = _process(pid)
        if identity:
            return identity["start"] if identity["same_user"] else ""
        # A denied process lookup is ambiguous. ERROR_INVALID_PARAMETER identifies an absent PID.
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        handle = kernel.OpenProcess(0x00100000, False, pid)
        if not handle:
            return "" if ctypes.get_last_error() == 87 else None
        try:
            return "" if kernel.WaitForSingleObject(handle, 0) == 0 else None
        finally:
            kernel.CloseHandle(handle)
    if sys.platform.startswith("linux"):
        proc = Path("/proc")
        try:
            stat = (proc / str(pid) / "stat").read_bytes().rpartition(b")")[2].split()
            if stat[0] in (b"Z", b"X"):
                return ""
            boot = (proc / "sys/kernel/random/boot_id").read_text().strip()
            if boot:
                return f"{boot}:{int(stat[19])}"
        except (OSError, IndexError, ValueError):
            pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return ""
    except (OSError, OverflowError):
        pass
    return None


def _birth_table(db):
    # Keep the original four-column lease readable/writable by an already running older worker.
    db.execute("CREATE TABLE IF NOT EXISTS worker_process (singleton INTEGER PRIMARY KEY, owner TEXT, pid INTEGER, birth TEXT)")


def _save_birth(db, token, pid):
    _birth_table(db)
    if not db.execute("SELECT 1 FROM worker_process WHERE singleton=1 AND owner=? AND pid=?", (token, pid)).fetchone():
        birth = _process_birth(pid)
        if birth:
            db.execute("INSERT OR REPLACE INTO worker_process VALUES (1,?,?,?)", (token, pid, birth))


def _claim(root, token, *, scheduled=False):
    with closing(_db(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS worker_lease (singleton INTEGER PRIMARY KEY, owner TEXT, expiry REAL, pid INTEGER)")
        now = time.time()
        row = db.execute("SELECT expiry,pid,owner FROM worker_lease WHERE singleton=1").fetchone()
        if row and row[0] > now:
            if row[1] == 0:  # A launch is reserved but a worker has not registered its PID.
                return False
            birth = _process_birth(row[1])
            _birth_table(db)
            stored = db.execute("SELECT birth FROM worker_process WHERE singleton=1 AND owner=? AND pid=?",
                                (row[2], row[1])).fetchone()
            if birth is None or (birth and (not stored or stored[0] == birth)):
                return False
        pid = 0 if scheduled else os.getpid()
        db.execute("INSERT OR REPLACE INTO worker_lease VALUES (1,?,?,?)", (token, now + LEASE_SECONDS, pid))
        if pid:
            _save_birth(db, token, pid)
        return True


def _release(root, token):
    with closing(_db(root)) as db, db:
        db.execute("DELETE FROM worker_lease WHERE singleton=1 AND owner=?", (token,))


def _renew(root, token):
    with closing(_db(root)) as db, db:
        owned = db.execute("UPDATE worker_lease SET expiry=?,pid=? WHERE singleton=1 AND owner=?",
                           (time.time() + LEASE_SECONDS, os.getpid(), token)).rowcount == 1
        if owned:
            _save_birth(db, token, os.getpid())
        return owned


def _task_name(root):
    # Standalone previews sharing the same paired inbox must not replace the installed task.
    launcher = _task_arguments(root)[2]
    scope = hashlib.sha256(os.fsencode(os.path.normcase(str(root.resolve()) + "\0" + launcher))).hexdigest()[:16]
    return "CrossDeviceCollab-Wake-" + scope


def _task_arguments(root):
    script = Path(__file__).resolve()
    if script.parents[3] == root.resolve() / "releases" and (root / "launch.py").is_file():
        return ["-I", "-B", str(root.resolve() / "launch.py"), "_wake-scheduled"]
    return ["-I", "-B", str(script), str(root.resolve()), "--scheduled"]


def _scheduled(root):
    """Adopt the pending launch, or recover a dead lease after the user's next sign-in."""
    from src.runtime import wake_recovery
    if wake_recovery.next_due(root, routes=ROUTES) is None:
        return
    with closing(_db(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        pending = db.execute("SELECT owner FROM worker_lease WHERE singleton=1 AND pid=0").fetchone()
        if pending:
            token = pending[0]
            db.execute("UPDATE worker_lease SET pid=?,expiry=? WHERE singleton=1",
                       (os.getpid(), time.time() + LEASE_SECONDS))
            _save_birth(db, token, os.getpid())
    if not pending:
        token = uuid4().hex
        if not _claim(root, token):
            return
    run(root, token)


def ensure(root):
    """Start at most one worker per installation. Its lifetime follows pending letters."""
    from src.runtime import wake_recovery
    if not (root / "state/wake-recovery.sqlite3").is_file():
        return "no_work"
    if wake_recovery.next_due(root, routes=ROUTES) is None:
        return "no_work"
    token = uuid4().hex
    windows = sys.platform == "win32"
    if not _claim(root, token, scheduled=windows):
        if windows:
            with closing(_db(root)) as db:
                if db.execute("SELECT 1 FROM worker_lease WHERE singleton=1 AND pid=0").fetchone():
                    return "unconfirmed"
        return "running"
    try:
        if windows:
            from src.runtime import jobs
            # Windows OpenSSH ends children with its session. The scheduler runs as the signed-in
            # user and hands the worker only the installation root, never any letter or address.
            args = _task_arguments(root)
            jobs.launch_user_worker(_task_name(root), Path(sys.executable).resolve().parent, args,
                                    reusable=True, resume_at_logon=args[-1] == "_wake-scheduled")
            until = time.monotonic() + 3
            while time.monotonic() < until:
                with closing(_db(root)) as db:
                    _birth_table(db)
                    if db.execute("SELECT 1 FROM worker_process WHERE owner=? AND pid>0", (token,)).fetchone():
                        return "started"
                time.sleep(.1)
            return "unconfirmed"
        child = subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).resolve()), str(root.resolve()), token],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 cwd=str(Path(__file__).resolve().parents[2]), close_fds=True,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), start_new_session=os.name != "nt")
        Thread(target=child.wait, daemon=True).start()
        with closing(_db(root)) as db, db:
            if db.execute("UPDATE worker_lease SET pid=? WHERE singleton=1 AND owner=?", (child.pid, token)).rowcount:
                _save_birth(db, token, child.pid)
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        _release(root, token)
        return "start_failed"
    return "started"


def resume(root):
    """Resume pending work after an xdev host restarts without delaying new mail on failure."""
    try:
        return ensure(root)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return "unconfirmed"


def run(root, token):
    from src.runtime import session_relay, wake_recovery
    drained = False
    try:
        while _renew(root, token):
            due = wake_recovery.next_due(root, routes=ROUTES)
            if due is None:
                drained = True
                break
            if due > time.time():
                time.sleep(min(POLL_SECONDS, max(0, due - time.time())))
                continue
            for route in ROUTES:
                route_due = wake_recovery.next_due(root, routes=(route,))
                if route_due is not None and route_due <= time.time():
                    allows = None if route == "local" else session_relay.wake_authorizer(root, route)
                    wake_recovery.tick(root, route=route, allows=allows)
    finally:
        _release(root, token)
        # A new letter can arrive while this worker is releasing its lease.
        if drained:
            ensure(root)


if __name__ == "__main__":
    root = Path(sys.argv[1])
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    if (root / "deps").is_dir():
        import site
        site.addsitedir(str(root / "deps"))
    if sys.argv[2] == "--scheduled":
        _scheduled(root)
    else:
        run(root, sys.argv[2])
