"""Run due native wake recoveries on the recipient host while it has pending work."""

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
from threading import Thread
import time
from uuid import uuid4


ROUTES = ("local", "ssh-mail", "relay", "sqs")
LEASE_SECONDS = 180
HANDOFF_RESERVATION_SECONDS = 30
POLL_SECONDS = 5
BACKOFF_SECONDS = 120
RO_TIMEOUT = 0.005
RESERVE_TIMEOUT = 0.08
REHEARSAL_LIFETIME = 48 * 60 * 60
REHEARSAL_REFRESH = 6 * 60 * 60
_ASYNC_THREADS = []
_RECENT_LEDGER_BUSY = {}


def _ledger_path(root):
    return Path(root) / "state/wake-recovery.sqlite3"


def _check_wake_companions(root):
    """Ensure wake-recovery.sqlite3 and any SQLite companion files are ordinary private files."""
    path = _ledger_path(root)
    for candidate in (path, *(path.with_name(path.name + s) for s in ("-journal", "-wal", "-shm"))):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Wake recovery ledger requires ordinary private files")
    return path


def _enable_wal(db, *, restore_timeout_ms=5000):
    """Opportunistically switch wake-recovery.sqlite3 to WAL outside any transaction."""
    if db.in_transaction:
        return
    try:
        db.execute("PRAGMA busy_timeout = 150")
        row = db.execute("PRAGMA journal_mode").fetchone()
        if row and str(row[0]).lower() != "wal":
            db.execute("PRAGMA journal_mode = WAL").fetchone()
    except sqlite3.Error:
        pass
    finally:
        try:
            db.execute(f"PRAGMA busy_timeout = {int(max(50, restore_timeout_ms))}")
        except sqlite3.Error:
            pass


def _db(root, *, timeout=5, enable_wal=True, create=True):
    path = _check_wake_companions(root)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    # create=False: an existing ledger only; a missing one raises sqlite3.OperationalError instead of re-creating it.
    db = sqlite3.connect(path.resolve().as_uri() + ("?mode=rwc" if create else "?mode=rw"), uri=True, timeout=timeout)
    try:
        if enable_wal:
            _enable_wal(db, restore_timeout_ms=int(timeout * 1000))
        return db
    except BaseException:
        db.close()
        raise


def _ro_db(root, *, timeout=RO_TIMEOUT):
    path = _check_wake_companions(root)
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout)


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
            stat_bytes = (proc / str(pid) / "stat").read_bytes().rpartition(b")")[2].split()
            if stat_bytes[0] in (b"Z", b"X"):
                return ""
            boot = (proc / "sys/kernel/random/boot_id").read_text().strip()
            if boot:
                return f"{boot}:{int(stat_bytes[19])}"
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


def _meta_table(db):
    db.execute("CREATE TABLE IF NOT EXISTS worker_meta (key TEXT PRIMARY KEY, value TEXT, updated_at REAL)")


def _clear_backoff(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_meta'").fetchone():
        db.execute("DELETE FROM worker_meta WHERE key='launch_backoff_until'")


def _get_backoff_until(db, tables=None):
    has_meta = ("worker_meta" in tables) if tables is not None else bool(
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_meta'").fetchone()
    )
    if not has_meta:
        return 0.0
    row = db.execute("SELECT value FROM worker_meta WHERE key='launch_backoff_until'").fetchone()
    if not row or not row[0]:
        return 0.0
    try:
        return float(row[0])
    except ValueError:
        return 0.0


def _save_birth(db, token, pid, precomputed_birth=None):
    _birth_table(db)
    if not db.execute("SELECT 1 FROM worker_process WHERE singleton=1 AND owner=? AND pid=?", (token, pid)).fetchone():
        birth = _process_birth(pid) if precomputed_birth is None else precomputed_birth
        if birth:
            db.execute("INSERT OR REPLACE INTO worker_process VALUES (1,?,?,?)", (token, pid, birth))


def _lease_holder_alive(holder_birth, stored_birth):
    return holder_birth is None or bool(holder_birth and (not stored_birth or stored_birth[0] == holder_birth))


def _peek_lease_outside_lock(root, *, timeout=1.0):
    if not _ledger_path(root).is_file():
        return None, None
    try:
        with closing(_ro_db(root, timeout=timeout)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_lease'").fetchone():
                return None, None
            row = db.execute("SELECT expiry,pid,owner FROM worker_lease WHERE singleton=1").fetchone()
    except sqlite3.Error:
        return None, None
    if not row or not row[1]:
        return row, ""
    return row, _process_birth(row[1])


def _claim(root, token, *, scheduled=False, timeout=5, respect_backoff=False):
    own_pid = 0 if scheduled else os.getpid()
    own_birth = "" if scheduled else _process_birth(own_pid)
    for _ in range(2):
        peeked, holder_birth = _peek_lease_outside_lock(root, timeout=min(timeout, 0.5))
        holder_pid = peeked[1] if peeked else None
        with closing(_db(root, timeout=timeout, enable_wal=(timeout >= 0.5))) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if respect_backoff and _get_backoff_until(db) > time.time():
                return False
            db.execute("CREATE TABLE IF NOT EXISTS worker_lease (singleton INTEGER PRIMARY KEY, owner TEXT, expiry REAL, pid INTEGER)")
            now = time.time()
            row = db.execute("SELECT expiry,pid,owner FROM worker_lease WHERE singleton=1").fetchone()
            if row and row[0] > now:
                if row[1] == 0:  # A launch is reserved but a worker has not registered its PID.
                    return False
                if row[1] != holder_pid:
                    # Holder PID changed between unlocked peek and BEGIN IMMEDIATE; retry outside lock.
                    continue
                _birth_table(db)
                stored = db.execute("SELECT birth FROM worker_process WHERE singleton=1 AND owner=? AND pid=?",
                                    (row[2], row[1])).fetchone()
                if _lease_holder_alive(holder_birth, stored):
                    return False
            ttl = HANDOFF_RESERVATION_SECONDS if scheduled else LEASE_SECONDS
            db.execute("INSERT OR REPLACE INTO worker_lease VALUES (1,?,?,?)", (token, now + ttl, own_pid))
            if own_pid:
                _save_birth(db, token, own_pid, precomputed_birth=own_birth)
                _clear_backoff(db)
            return True
    return False


def _release(root, token):
    if not _ledger_path(root).is_file():
        return
    with closing(_db(root, create=False)) as db, db:
        db.execute("DELETE FROM worker_lease WHERE singleton=1 AND owner=?", (token,))


def _renew(root, token):
    # The lease lives in the ledger. A running worker whose installation folder was removed (uninstall, or a test
    # fixture's TemporaryDirectory cleanup) stops here; it never re-creates state/wake-recovery.sqlite3, which made
    # the folder removal fail with WinError 145 "directory not empty" (deploy.test_paired_folder_mail, 12-15).
    if not _ledger_path(root).is_file():
        return False
    own_pid = os.getpid()
    own_birth = _process_birth(own_pid)
    with closing(_db(root, create=False)) as db, db:
        owned = db.execute("UPDATE worker_lease SET expiry=?,pid=? WHERE singleton=1 AND owner=?",
                           (time.time() + LEASE_SECONDS, own_pid, token)).rowcount == 1
        if owned:
            _save_birth(db, token, own_pid, precomputed_birth=own_birth)
            _clear_backoff(db)
        return owned


def _record_launch_failure(root, token, reason):
    if not _ledger_path(root).is_file():
        return
    try:
        with closing(_db(root, timeout=1.0)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _meta_table(db)
            now = time.time()
            db.execute("INSERT OR REPLACE INTO worker_meta VALUES ('launch_backoff_until',?,?)",
                       (str(now + BACKOFF_SECONDS), now))
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_lease'").fetchone():
                db.execute("DELETE FROM worker_lease WHERE singleton=1 AND owner=? AND pid=0", (token,))
    except (OSError, ValueError, sqlite3.Error):
        pass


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


def _rehearsal(root):
    if sys.platform != "win32":
        return False
    try:
        root = root.resolve(strict=True)
        marker = root / "state/product/wake-rehearsal.json"
        if not marker.is_file() or marker.stat().st_size > 4096:
            return False
        if any(p.is_symlink() or p.is_junction() for p in (marker, *marker.parents)):
            return False
        from src.runtime.device_names import nondefault_windows_root
        if not nondefault_windows_root(root):
            return False
        return json.loads(marker.read_bytes()) == {"schema": 1, "root": os.path.normcase(str(root))}
    except (OSError, ValueError, RuntimeError):
        return False


@contextmanager
def _rehearsal_change(root):
    # Only Scheduler mutations compete for this lock. A slow Windows provider
    # must not stall commits to the real wake queue or message database.
    lock = root / "state/product/wake-task.lock"
    if lock.is_symlink() or lock.is_junction():
        raise ValueError("Invalid rehearsal task lock")
    with closing(sqlite3.connect(lock, timeout=30)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        yield


def _register_rehearsal(root, *, start):
    from src.runtime import jobs
    with _rehearsal_change(root):
        jobs.launch_user_worker(_task_name(root), Path(sys.executable).resolve().parent, _task_arguments(root),
                                reusable=True, resume_at_logon=True, rehearsal_until=time.time() + REHEARSAL_LIFETIME,
                                start=start)


def normalize_worker_for_wire(worker):
    """Map review.7 fine-grained local worker states onto the 5-value cross-device wire set (Section 3.3)."""
    if worker == "starting":
        return "started"
    if worker in {"deferred", "backoff"}:
        return "unconfirmed"
    if worker in {"started", "running", "no_work", "start_failed", "unconfirmed"}:
        return worker
    return "unconfirmed"


def _clear_drained_task(root):
    """Check outstanding work under the same Scheduler lock as the next registration."""
    if not _rehearsal(root):
        return
    from src.runtime import jobs
    for attempt in range(2):
        try:
            with _rehearsal_change(root):
                if not _ledger_path(root).is_file():
                    return
                with closing(_ro_db(root, timeout=1.0)) as db:
                    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wakes'").fetchone():
                        return
                    marks = ",".join("?" for _ in ROUTES)
                    if db.execute("SELECT 1 FROM wakes WHERE state IN ('pending','claimed','notice_due') "
                                  f"AND route IN ({marks}) LIMIT 1", ROUTES).fetchone():
                        return
                jobs.remove_rehearsal_worker(_task_name(root), Path(sys.executable).resolve().parent, _task_arguments(root))
                return
        except (OSError, sqlite3.Error, ValueError):
            return
        except (RuntimeError, subprocess.TimeoutExpired):
            # A timed-out delete is idempotent; recheck both queue and exact
            # registration. The Scheduler-owned expiry also survives root loss.
            if not attempt:
                time.sleep(1)


def _scheduled(root):
    """Adopt the pending launch, or recover a dead lease after the user's next sign-in."""
    from src.runtime import wake_recovery
    if wake_recovery.next_due(root, routes=ROUTES) is None:
        _clear_drained_task(root)
        return
    own_pid = os.getpid()
    own_birth = _process_birth(own_pid)
    with closing(_db(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        pending = None
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_lease'").fetchone():
            pending = db.execute("SELECT owner FROM worker_lease WHERE singleton=1 AND pid=0").fetchone()
        if pending:
            token = pending[0]
            db.execute("UPDATE worker_lease SET pid=?,expiry=? WHERE singleton=1",
                       (own_pid, time.time() + LEASE_SECONDS))
            _save_birth(db, token, own_pid, precomputed_birth=own_birth)
            _clear_backoff(db)
    if not pending:
        token = uuid4().hex
        if not _claim(root, token):
            return
        run(root, token, refresh_on_start=True)
    else:
        run(root, token)


def _launch_worker_for_token(root, token, *, confirm_seconds=3.0):
    from src.runtime import jobs
    mocked = getattr(jobs.launch_user_worker, "__module__", "") != "src.runtime.jobs"
    use_direct_proc = (
        sys.platform != "win32"
        or (os.environ.get("XDEV_NO_REAL_SCHEDULER") == "1" and not mocked)
    )
    if not use_direct_proc:
        if os.environ.get("XDEV_FORBID_REAL_SCHEDULER") == "1" and not mocked:
            raise AssertionError("Real Windows Task Scheduler is forbidden in isolated test runs")
        args = _task_arguments(root)
        if _rehearsal(root):
            _register_rehearsal(root, start=True)
        else:
            jobs.launch_user_worker(_task_name(root), Path(sys.executable).resolve().parent, args,
                                    reusable=True, resume_at_logon=args[-1] == "_wake-scheduled")
        until = time.monotonic() + confirm_seconds
        while time.monotonic() < until:
            if not _ledger_path(root).is_file():
                return "unconfirmed"
            with closing(_ro_db(root, timeout=0.5)) as db:
                if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_process'").fetchone()
                        and db.execute("SELECT 1 FROM worker_process WHERE owner=? AND pid>0", (token,)).fetchone()):
                    return "started"
            time.sleep(.1)
        return "unconfirmed"
    child = subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).resolve()), str(root.resolve()), token],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             cwd=str(Path(__file__).resolve().parents[2]), close_fds=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), start_new_session=os.name != "nt")
    Thread(target=child.wait, daemon=True).start()
    child_birth = _process_birth(child.pid)
    with closing(_db(root)) as db, db:
        if db.execute("UPDATE worker_lease SET pid=?,expiry=? WHERE singleton=1 AND owner=?",
                      (child.pid, time.time() + LEASE_SECONDS, token)).rowcount:
            _save_birth(db, token, child.pid, precomputed_birth=child_birth)
            _clear_backoff(db)
    return "started"


def _async_launch_entry(root, token, *, confirm_seconds=3.0):
    if not _ledger_path(root).is_file():
        return "no_work"
    try:
        outcome = _launch_worker_for_token(root, token, confirm_seconds=confirm_seconds)
    except (OSError, ValueError, sqlite3.Error, RuntimeError, subprocess.TimeoutExpired):
        _record_launch_failure(root, token, "start_failed")
        return "start_failed"
    if outcome != "started":
        _record_launch_failure(root, token, "unconfirmed")
    return outcome


def _track_thread(t):
    _ASYNC_THREADS[:] = [th for th in _ASYNC_THREADS if th.is_alive()]
    _ASYNC_THREADS.append(t)
    t.start()


def wait_async_launches(timeout=5.0):
    deadline = time.monotonic() + timeout
    for th in list(_ASYNC_THREADS):
        rem = max(0.0, deadline - time.monotonic())
        th.join(timeout=rem)
    _ASYNC_THREADS[:] = [th for th in _ASYNC_THREADS if th.is_alive()]


def _spawn_detached_helper(root, mode, token=None):
    """Single detached-helper spawn choke point; stubbed at class level across all isolated test runs."""
    from src.runtime import cli_result, jobs
    mocked = getattr(jobs.launch_user_worker, "__module__", "") != "src.runtime.jobs"
    inproc = (
        sys.platform != "win32"
        or cli_result.collecting()
        or mocked
        or os.environ.get("XDEV_FORBID_REAL_SCHEDULER") == "1"
        or os.environ.get("XDEV_NO_REAL_SCHEDULER") == "1"
    )
    if inproc:
        if mode == "rearm":
            def _rearm_run():
                if _ledger_path(root).is_file():
                    from src.runtime import wake_recovery
                    wake_recovery.rearm_all_eligible(Path(root))
            _track_thread(Thread(target=_rearm_run, daemon=True))
            return "starting"
        confirm = 0.2 if mocked else 3.0
        _track_thread(Thread(target=_async_launch_entry, args=(Path(root), token),
                             kwargs={"confirm_seconds": confirm}, daemon=True))
        return "starting"
    exe = Path(sys.executable).with_name("pythonw.exe")
    if not exe.is_file():
        exe = Path(sys.executable)
    flags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )
    argv = ([str(exe), "-I", "-B", str(Path(__file__).resolve()), str(Path(root).resolve()), "rearm"]
            if mode == "rearm" else
            [str(exe), "-I", "-B", str(Path(__file__).resolve()), str(Path(root).resolve()), "--launch-detached", token])
    subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(Path(__file__).resolve().parents[2]),
        close_fds=True,
        creationflags=flags,
    )
    return "starting"


def _dispatch_detached_launch(root, token):
    return _spawn_detached_helper(root, "--launch-detached", token)


def dispatch_rearm_detached(root):
    """Hand off parked_static re-arming with root-only argv so read-only callers never take a write lock."""
    return _spawn_detached_helper(root, "rearm")


def ensure(root):
    """Start at most one worker per installation. Its lifetime follows pending letters."""
    from src.runtime import wake_recovery
    _check_wake_companions(root)
    if not _ledger_path(root).is_file():
        return "no_work"
    if wake_recovery.next_due(root, routes=ROUTES) is None:
        return "no_work"
    token = uuid4().hex
    windows = sys.platform == "win32"
    if not _claim(root, token, scheduled=windows):
        if windows:
            with closing(_ro_db(root, timeout=1.0)) as db:
                if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_lease'").fetchone()
                        and db.execute("SELECT 1 FROM worker_lease WHERE singleton=1 AND pid=0 AND expiry>?",
                                       (time.time(),)).fetchone()):
                    return "unconfirmed"
        return "running"
    try:
        return _launch_worker_for_token(root, token, confirm_seconds=3.0)
    except (OSError, ValueError, sqlite3.Error, RuntimeError, subprocess.TimeoutExpired):
        _record_launch_failure(root, token, "start_failed")
        return "start_failed"


_ORIG_ENSURE = ensure


def _resume_readonly(root):
    """Zero-write-lock fast probe for read-only CLI/MCP paths; hands off launches asynchronously."""
    from src.runtime import wake_recovery
    path = _check_wake_companions(root)
    if not path.is_file():
        return "no_work"
    deadline = time.monotonic() + RESERVE_TIMEOUT
    try:
        with closing(_ro_db(root, timeout=RO_TIMEOUT)) as db:
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 500)
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "wakes" not in tables:
                return "no_work"
            due = wake_recovery._next_wake_due_on_db(db, ROUTES)
            if due is None:
                return "no_work"
            lease = (db.execute("SELECT owner,expiry,pid FROM worker_lease WHERE singleton=1").fetchone()
                     if "worker_lease" in tables else None)
            stored_birth = (db.execute("SELECT birth FROM worker_process WHERE singleton=1 AND owner=? AND pid=?",
                                       (lease[0], lease[2])).fetchone()
                            if (lease and lease[2] and "worker_process" in tables) else None)
            backoff_until = _get_backoff_until(db, tables)
    except sqlite3.OperationalError as err:
        if wake_recovery._busy(err):
            _RECENT_LEDGER_BUSY[os.path.normcase(str(path.resolve()))] = time.monotonic()
            return "deferred"
        # INTERRUPT is the progress-handler deadline above. On this mode=ro connection to the WAL
        # ledger, READONLY_RECOVERY and READONLY_CANTINIT (primary code READONLY) are transient:
        # a writer is recovering or initialising the WAL index. Both mean "try again later".
        if (getattr(err, "sqlite_errorcode", 0) & 255) in (sqlite3.SQLITE_READONLY, sqlite3.SQLITE_INTERRUPT):
            return "deferred"
        return "unconfirmed"
    except sqlite3.Error:
        return "unconfirmed"

    now = time.time()
    if lease and lease[1] and lease[1] > now:
        if lease[2] == 0:
            return "unconfirmed"
        live_birth = _process_birth(lease[2])
        if _lease_holder_alive(live_birth, stored_birth):
            return "running"

    if backoff_until > now:
        return "backoff"

    token = uuid4().hex
    try:
        claimed = _claim(root, token, scheduled=True, timeout=RESERVE_TIMEOUT, respect_backoff=True)
    except sqlite3.OperationalError as err:
        if wake_recovery._busy(err):
            _RECENT_LEDGER_BUSY[os.path.normcase(str(path.resolve()))] = time.monotonic()
            return "deferred"
        return "unconfirmed"
    except (OSError, ValueError, sqlite3.Error):
        return "unconfirmed"

    if not claimed:
        try:
            with closing(_ro_db(root, timeout=RO_TIMEOUT)) as db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if _get_backoff_until(db, tables) > time.time():
                    return "backoff"
                if "worker_lease" in tables and db.execute(
                        "SELECT 1 FROM worker_lease WHERE singleton=1 AND pid=0 AND expiry>?", (time.time(),)).fetchone():
                    return "unconfirmed"
        except sqlite3.Error:
            return "deferred"
        return "running"

    try:
        return _dispatch_detached_launch(root, token)
    except (OSError, ValueError, RuntimeError):
        _record_launch_failure(root, token, "start_failed")
        return "start_failed"


def resume(root):
    """Resume pending work after an xdev host restarts without delaying read-only commands."""
    try:
        if ensure is not _ORIG_ENSURE:
            return ensure(root)
        return _resume_readonly(root)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return "unconfirmed"


def run(root, token, *, refresh_on_start=False):
    from src.runtime import session_relay, wake_recovery
    drained = False
    rehearsal = _rehearsal(root)
    refresh_at = time.monotonic() + (0 if refresh_on_start else REHEARSAL_REFRESH)
    read_errors = 0

    def _handle_read_error(err):
        nonlocal read_errors
        if isinstance(err, sqlite3.OperationalError) and not wake_recovery._busy(err):
            raise err
        read_errors += 1
        if read_errors >= 12:
            _record_launch_failure(root, token, "ledger_read_backoff")
            return False
        time.sleep(min(POLL_SECONDS, 0.5 * 2 ** min(read_errors, 4)))
        return True

    try:
        while _renew(root, token):
            try:
                due = wake_recovery.next_due(root, routes=ROUTES)
                read_errors = 0
            except (sqlite3.OperationalError, OSError) as err:
                if not _handle_read_error(err):
                    break
                continue
            if due is None:
                drained = True
                break
            if rehearsal and time.monotonic() >= refresh_at and _rehearsal(root):
                try:
                    _register_rehearsal(root, start=False)
                    refresh_at = time.monotonic() + REHEARSAL_REFRESH
                except (OSError, ValueError, sqlite3.Error, RuntimeError, subprocess.TimeoutExpired):
                    refresh_at = time.monotonic() + 300
            now_before = time.time()
            if due > now_before:
                time.sleep(min(POLL_SECONDS, max(0, due - now_before)))
                continue
            aborted = False
            for route in ROUTES:
                try:
                    route_due = wake_recovery.next_due(root, routes=(route,))
                    read_errors = 0
                except (sqlite3.OperationalError, OSError) as err:
                    if not _handle_read_error(err):
                        aborted = True
                    break
                if route_due is not None and route_due <= time.time():
                    allows = None if route == "local" else session_relay.wake_authorizer(root, route)
                    wake_recovery.tick(root, route=route, allows=allows, limit=1)
            if aborted:
                break
            try:
                still_due = wake_recovery.next_due(root, routes=ROUTES)
                read_errors = 0
            except (sqlite3.OperationalError, OSError) as err:
                if not _handle_read_error(err):
                    break
                continue
            if still_due is not None and still_due <= time.time():
                time.sleep(0.5)
    finally:
        if _ledger_path(root).is_file():
            try:
                _release(root, token)
            except (OSError, ValueError, sqlite3.Error):
                pass
        # A new letter can arrive while this worker is releasing its lease.
        if drained:
            if rehearsal:
                _clear_drained_task(root)
            ensure(root)


if __name__ == "__main__":
    root = Path(sys.argv[1])
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    if (root / "deps").is_dir():
        import site
        site.addsitedir(str(root / "deps"))
    if sys.argv[2] == "--scheduled":
        _scheduled(root)
    elif sys.argv[2] == "--launch-detached":
        _async_launch_entry(root, sys.argv[3])
    elif sys.argv[2] in ("rearm", "--rearm-detached"):
        from src.runtime import wake_recovery
        wake_recovery.rearm_all_eligible(root)
    else:
        run(root, sys.argv[2])
