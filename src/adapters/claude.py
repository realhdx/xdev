"""Original Claude chats with a pinned legacy receiver and an opt-in official channel.

Only a matching live 2.1.325 peerProtocol=1 registration can be written.
Published peerToken is read inside a bounded local helper, never returned.
A pipe write has no admission ACK: only the original user trace can confirm it.
"""

from contextlib import ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import stat
import subprocess
import sys
from uuid import UUID


VERSION = "2.1.325"
WRITE_TIMEOUT = 8
TRACE_BYTES = 64 * 1024 * 1024
RECIPE_SCOPE = "local-default"
BASELINE_RECIPE = "legacy-trace-v1"
CHANNEL_RECIPE = "official-channel-v1"
AMBIGUOUS_ROOT = {"ambiguous_live_registration", "ambiguous_original_trace", "discovery_incomplete"}


def _canonical_session(value):
    try:
        result = str(UUID(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("Supply the canonical UUID of the existing Claude chat") from exc
    if result != value.lower():
        raise ValueError("Supply the canonical UUID of the existing Claude chat")
    return result


def _regular(path, maximum):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or path.is_symlink()
            or getattr(info, "st_file_attributes", 0) & 0x400 or info.st_size > maximum):
        raise ValueError("Claude registration file is not a bounded regular file")
    return info


def _home(override):
    # Callers pass a resolved override; effective_root alone reads the root variables.
    home = Path(override).expanduser()
    if not home.is_absolute():
        raise ValueError("Claude home must be an absolute path on the recipient device")
    return home


def _process(pid):
    """Read identity/time/image and compare owner to ourselves; never read env."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                               ctypes.POINTER(wintypes.DWORD)]
    security.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    security.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    security.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]

    def owner(handle):
        token = wintypes.HANDLE()
        if not security.OpenProcessToken(handle, 8, ctypes.byref(token)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            size = wintypes.DWORD()
            security.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
            data = ctypes.create_string_buffer(size.value)
            if not security.GetTokenInformation(token, 1, data, size, ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            sid = ctypes.cast(data, ctypes.POINTER(ctypes.c_void_p))[0]
            rendered = wintypes.LPWSTR()
            if not security.ConvertSidToStringSidW(sid, ctypes.byref(rendered)):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                return rendered.value
            finally:
                kernel.LocalFree(ctypes.cast(rendered, ctypes.c_void_p))
        finally:
            kernel.CloseHandle(token)

    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        exit_code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)) or exit_code.value != 259:
            return None
        created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(x) for x in (created, exited, system, user))):
            return None
        buffer, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
        if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return None
        return {"start": str((created.dwHighDateTime << 32) | created.dwLowDateTime),
                "image": buffer.value, "same_user": owner(handle) == owner(kernel.GetCurrentProcess()),
                "pid_domain": "win32:" + socket.gethostname().lower()}
    except (OSError, ValueError):
        return None
    finally:
        kernel.CloseHandle(handle)


def _pipe_name(value):
    # Pinned 2.1.325 CM/oye/yzo: rebuild \\.\pipe\ plus ASCII-lowercase
    # LOCAL\name, then sD hashes its UTF-8 bytes. The accepted alphabet is ASCII.
    if not isinstance(value, str):
        raise ValueError("Invalid Claude pipe")
    match = re.fullmatch(r"\\\\\.\\pipe\\(?:LOCAL\\)?(cc-msg-[0-9a-f]{32})", value, re.I)
    if match is None:
        raise ValueError("Invalid Claude native pipe namespace")
    return value.lower()


def _scan(home, session):
    """Bounded scan of one home: (pinned registrations, count of other live ones).

    The count covers a registration of this session whose process passes the same liveness
    checks but whose version, peer protocol or image is not the pinned one. It is only reported;
    nothing is ever written to it.
    """
    directory = home / "sessions"
    if not directory.is_dir() or directory.is_symlink():
        return [], 0
    found, unverified = [], 0
    for index, metadata in enumerate(directory.glob("*.json")):
        if index >= 1024:
            raise ValueError("Claude registration discovery limit reached")
        if not metadata.stem.isascii() or not metadata.stem.isdigit():
            continue
        try:
            _regular(metadata, 32768)
            row = json.loads(metadata.read_text(encoding="utf-8-sig"))
            if not isinstance(row, dict) or row.get("sessionId") != session:
                continue
            pid = int(metadata.stem)
            if pid <= 0 or metadata.stem != str(pid) or row.get("pid") != pid:
                continue
            pinned = (row.get("version") == VERSION and type(row.get("peerProtocol")) is int
                      and row["peerProtocol"] == 1)
            process = _process(pid)
            if not process or not process["same_user"]:
                continue
            start = row.get("procStartFt", row.get("procStart"))
            if not isinstance(start, str) or start != process["start"]:
                continue
            if row.get("pidDomain") != process["pid_domain"]:
                continue
            image = process["image"].replace("\\", "/")
            if not pinned or not re.search(r"/claude-code/2\.1\.325/[0-9a-f]{12}/claude\.exe$", image, re.I):
                unverified += 1
                continue
            pipe = row.get("messagingSocketPath")
            canonical = _pipe_name(pipe)
            key = directory / f"{pid}.{hashlib.sha256(canonical.encode()).hexdigest()}.key"
            _regular(key, 4096)  # Contents are deliberately not read here.
            found.append({"metadata": str(metadata), "key_file": str(key), "pipe": pipe,
                          "pid": pid, "start": start, "pid_domain": process["pid_domain"],
                          "session": session, "home": str(home), "version": VERSION, "peer_protocol": 1})
        except (OSError, ValueError, TypeError):
            continue
    return found, unverified


def _registrations(home, session):
    return _scan(home, session)[0]


def _discover(home, session):
    found = _registrations(home, session)
    return found[0] if len(found) == 1 else None


def _candidate_homes():
    """Only the known user config and bounded Desktop managed-session trees."""
    candidates = [Path.home() / ".claude"]
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return candidates, False
    nodes = 0
    for family in ("Claude-3p", "Claude", "Claude-Data"):
        frontier = [Path(local) / family / "local-agent-mode-sessions"]
        for _ in range(3):
            following = []
            for parent in frontier:
                try:
                    with os.scandir(parent) as entries:
                        for count, entry in enumerate(entries):
                            nodes += 1
                            if count >= 32 or nodes > 192:
                                return candidates, True
                            if entry.is_dir(follow_symlinks=False):
                                following.append(Path(entry.path))
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except OSError:
                    return candidates, True
            frontier = following
        candidates.extend(path / ".claude" for path in frontier)
    unique = {os.path.normcase(str(path)): path for path in candidates}
    return list(unique.values()), False


def _select_home(override, session):
    """(home, registration, reason, unverified live count) under one override or the default homes."""
    if override:
        candidates, incomplete = [_home(override)], False
    else:
        candidates, incomplete = _candidate_homes()
    active, unverified = [], 0
    for home in candidates:
        try:
            pinned, others = _scan(home, session)
        except (OSError, ValueError):
            incomplete = True
            continue
        active.extend((home, item) for item in pinned)
        unverified += others
    if incomplete:
        return None, None, "discovery_incomplete", unverified
    if len(active) > 1:
        return None, None, "ambiguous_live_registration", unverified
    if active:
        return *active[0], None, unverified
    offline = [home for home in candidates if (home / "projects/session" / (session + ".jsonl")).is_file()]
    if len(offline) > 1:
        return None, None, "ambiguous_original_trace", unverified
    if offline:
        return offline[0], None, "session_offline", unverified
    return (candidates[0] if override else None), None, "no_live_registration", unverified


ROOT_VARIABLES = ("XDEV_CLAUDE_HOME", "CLAUDE_CONFIG_DIR")
READINESS_DETAILS = {
    "reason": ("session_offline", "no_live_registration", "live_registration_unverified_version",
               "ambiguous_live_registration", "ambiguous_original_trace", "discovery_incomplete",
               "receiver_root_unverified", "legacy_recipe_retired", "channel_binding_unverified", "no_host_receiver",
               "recipe_policy_unverified"),
    "resolution": ("registered_official_queue",),
    "excluded_route": ("legacy", "official_channel", "both"),
    "queue_registration": ("registered", "missing", "unverified"),
}


def effective_root(session, claude_home=None, *, in_delivery_process, pinned_home=None):
    """Resolve the Claude root that delivery to this exact address uses. Read-only.

    Delivery, wake retries and the readiness hook all call this, so they cannot disagree about
    the root. Precedence: the address's claude_home; then the delivering process's
    XDEV_CLAUDE_HOME, then CLAUDE_CONFIG_DIR; then pinned_home, the home a delivery ledger row
    reserved for this letter; then the bounded default homes under the delivering process's
    USERPROFILE and LOCALAPPDATA.

    in_delivery_process=False is for a process that only describes the address, such as a sender
    checking its own return address. The variables and default homes then belong to another
    process: without an address claude_home the root cannot be rebuilt here, the reason is
    receiver_root_unverified, and nothing is scanned. This process's own environment never
    stands in for the receiver's.
    """
    unresolved = {"home": None, "registration": None, "unverified_live": 0}
    if claude_home:
        override, source = claude_home, "address"
    elif not in_delivery_process:
        return {**unresolved, "source": "receiver_environment", "reason": "receiver_root_unverified"}
    else:
        override = next((os.environ[name] for name in ROOT_VARIABLES if os.environ.get(name)), None)
        source = "receiver_environment" if override else "default_discovery"
    if override is None and pinned_home:
        return {**unresolved, "source": "ledger", "home": Path(pinned_home), "reason": None}
    home, registration, reason, unverified = _select_home(override, session)
    return {"source": source, "home": home, "registration": registration, "reason": reason,
            "unverified_live": unverified}


def observed_legacy_readiness(found):
    """Describe a completed read-only root check using public reason codes."""
    reason = found.get("reason")
    if found["registration"] is not None:
        return {"state": "ready"}
    if reason in ("discovery_incomplete", "receiver_root_unverified"):
        return {"state": "incomplete", "reason": reason}
    if reason in ("ambiguous_live_registration", "ambiguous_original_trace"):
        return {"state": "ambiguous", "reason": reason}
    if found.get("unverified_live"):
        # Live, but not a version this adapter writes to: not offline, and activation would not help.
        return {"state": "not_ready", "status": "binding_unverified", "reason": "live_registration_unverified_version"}
    return {"state": "not_ready", "status": "requires_activation", "reason": reason or "no_live_registration"}


def recipe_route_states(root, session):
    """Inspect preferences for the two default-profile routes without registering a receiver."""
    from src.adapters import recipes
    states = {}
    unavailable = {"legacy": "unverified", "channel": "unverified", "recipe_state": "history_unavailable"}
    for key, label in (("legacy", BASELINE_RECIPE), ("channel", CHANNEL_RECIPE)):
        try:
            decision = recipes.decide(root, "claude", session, scope=RECIPE_SCOPE,
                                      baseline=BASELINE_RECIPE, observed=label)
            if decision.get("recipe_state") == "history_unavailable":
                return unavailable
            states[key] = decision["state"]
            if decision.get("recipe_state"):
                states["recipe_state"] = decision["recipe_state"]
        except (OSError, ValueError, sqlite3.Error):
            return unavailable
    return states


def route_readiness(root, session, claude_home=None, *, allow_queue=False, in_delivery_process=False):
    """Check only the routes this exact address and requested placement can use."""
    session = _canonical_session(session)
    if claude_home or any(os.environ.get(key) for key in ROOT_VARIABLES):
        found = effective_root(session, claude_home, in_delivery_process=in_delivery_process)
        return observed_legacy_readiness(found)
    policies = recipe_route_states(root, session)
    if policies.get("recipe_state") == "history_unavailable":
        return {"state": "incomplete", "reason": "recipe_policy_unverified"}
    legacy_retired = policies["legacy"] == "retired"
    channel_retired = allow_queue and policies["channel"] == "retired"
    extras = {}
    if legacy_retired or channel_retired:
        extras["excluded_route"] = ("both" if legacy_retired and channel_retired else
                                    "legacy" if legacy_retired else "official_channel")
    if legacy_retired and (not allow_queue or channel_retired):
        return {"state": "not_ready", "status": "binding_unverified", "reason": "legacy_recipe_retired", **extras}
    queue_registration = None
    if allow_queue and not channel_retired:
        try:
            queue_registration = "registered" if registered_channel(root, session) else "missing"
        except (OSError, ValueError):
            queue_registration = "unverified"
        if queue_registration == "registered" and (legacy_retired or policies["channel"] in ("canonical", "temporary")):
            return {"state": "ready", "resolution": "registered_official_queue", **extras}
    found = effective_root(session, claude_home, in_delivery_process=in_delivery_process)
    legacy = observed_legacy_readiness(found)
    if legacy["state"] == "ready" and not legacy_retired:
        return {**legacy, **extras}
    if queue_registration:
        extras["queue_registration"] = queue_registration
    if queue_registration == "registered":
        # A fallback queue needs a definite miss on the original route. The sender
        # cannot reconstruct the receiver's environment or decide that gate from registration.
        if legacy["state"] == "not_ready":
            return {"state": "ready", "resolution": "registered_official_queue"}
        return {**legacy, **extras}
    if queue_registration == "unverified":
        return {"state": "incomplete", "reason": "channel_binding_unverified", **extras}
    if legacy["state"] == "ready":
        # The legacy receiver was found but policy excludes it. The authorized
        # queue could carry the letter once its exact official receiver registers.
        return {"state": "not_ready", "status": "requires_activation", "reason": "no_host_receiver", **extras}
    return {**legacy, **extras}


def readiness(root, session, claude_home=None, *, allow_queue=False):
    return route_readiness(root, session, claude_home, allow_queue=allow_queue)


def _peer_token(registration):
    path = Path(registration["key_file"])
    _regular(path, 4096)
    key = json.loads(path.read_text(encoding="utf-8-sig"))
    if (not isinstance(key, dict) or not isinstance(key.get("peerToken"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", key["peerToken"])
            or key.get("procStartFt", key.get("procStart")) != registration["start"]
            or key.get("pidDomain") != registration["pid_domain"]):
        raise ValueError("Published Claude peer key does not match the registered process")
    return key["peerToken"]


def _open_pipe(registration):
    """OPEN_EXISTING, then bind the actual pipe server PID to the registry."""
    if sys.platform != "win32":
        raise OSError("Native Windows pipe required")
    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetNamedPipeServerProcessId.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW(registration["pipe"], 0x40000000, 0, None, 3, 0, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise OSError("Claude pipe could not be opened")
    try:
        server = wintypes.DWORD()
        if not kernel.GetNamedPipeServerProcessId(handle, ctypes.byref(server)) or server.value != registration["pid"]:
            raise ValueError("Claude pipe server does not match the registered PID")
        process = _process(server.value)
        if not process or not process["same_user"] or process["start"] != registration["start"]:
            raise ValueError("Claude pipe process changed before write")
        descriptor = msvcrt.open_osfhandle(int(handle), os.O_WRONLY | os.O_BINARY)
        handle = None  # The CRT descriptor now owns the handle.
        try:
            return os.fdopen(descriptor, "wb", buffering=0)
        except BaseException:
            os.close(descriptor)
            raise
    finally:
        if handle is not None:
            kernel.CloseHandle(handle)


def _worker(request):
    expected = request["registration"]
    current = _discover(Path(expected["home"]), expected["session"])
    if current != expected:
        raise ValueError("Claude registration changed before write")
    token = _peer_token(current)
    frames = [{"type": "auth", "token": token},
              {"type": "user", "session_id": current["session"],
               "message": {"role": "user", "content": request["notice"]}}]
    wire = ("\n".join(json.dumps(frame, ensure_ascii=False) for frame in frames) + "\n").encode("utf-8")
    with _open_pipe(current) as pipe:
        view = memoryview(wire)
        while view:
            written = pipe.write(view)
            if not written:
                raise OSError("Incomplete Claude pipe write")
            view = view[written:]
    return {"ok": True, "write_status": "written_unverified", "auth_kind": "published_peer"}


def _write_bounded(registration, notice):
    payload = json.dumps({"registration": registration, "notice": notice}).encode("utf-8")
    try:
        result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()), "--pipe-write"],
                                input=payload, capture_output=True, timeout=WRITE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"write_status": "unknown", "error_code": "CLAUDE_PIPE_TIMEOUT"}
    except OSError:
        return {"write_status": "unknown", "error_code": "CLAUDE_HELPER_UNAVAILABLE"}
    try:
        response = json.loads(result.stdout.decode("utf-8"))
    except (ValueError, UnicodeError):
        response = {}
    if result.returncode or not isinstance(response, dict) or response.get("write_status") != "written_unverified":
        return {"write_status": "unknown", "error_code": "CLAUDE_PIPE_WRITE_UNVERIFIED"}
    return {"write_status": "written_unverified", "auth_kind": "published_peer"}


def _trace_marker(home, session, marker):
    # The native Desktop managed-session layout. Do not scan unrelated chats.
    path = home / "projects" / "session" / (session + ".jsonl")
    try:
        _regular(path, 1024 * 1024 * 1024)
        size = path.stat().st_size
        with path.open("rb") as stream:
            if size > TRACE_BYTES:
                stream.seek(size - TRACE_BYTES)
                stream.readline()
            while line := stream.readline(1024 * 1024 + 1):
                if len(line) > 1024 * 1024:
                    while line and not line.endswith(b"\n"):
                        line = stream.readline(1024 * 1024 + 1)
                    continue
                if marker.encode("utf-8") not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("type") != "user" or row.get("sessionId", session) != session:
                    continue
                content = (row.get("message") or {}).get("content")
                texts = [content] if isinstance(content, str) else [
                    block.get("text", "") for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                ] if isinstance(content, list) else []
                if any(text.startswith(marker + " ") for text in texts if isinstance(text, str)):
                    return {"evidence": "original_trace_user_marker", "timestamp": row.get("timestamp")}
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return None


def _admissions(root):
    directory = root / "state"
    directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(directory / "claude-admissions.sqlite3", timeout=5)
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS admissions (
            session TEXT NOT NULL, message_id TEXT NOT NULL, home TEXT NOT NULL,
            notice_id TEXT NOT NULL, admitted INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(session,message_id))""")
    return db


def _unknown(receipt, **details):
    return {"ok": False, "status": "unknown", "outcome": "unknown", "model_status": "unverified",
            "error_code": "CLAUDE_ADMISSION_UNVERIFIED", "retry_policy": "check_only_no_rewrite",
            "error_message": "No admission ACK. Check the exact original chat marker or receipt; this ID will not be written again.",
            **receipt, **details}


def _activation(receipt, reason):
    return {"ok": False, "status": "requires_activation", "error_code": "CLAUDE_REQUIRES_ACTIVATION",
            **receipt, "requires_activation": True, "gui_required": True, "diagnostic_code": reason,
            "next_action": "Activate the exact original Claude Desktop chat and submit a short attributed notice with notice_id; verify its marker/receipt. No CLI resume or permission changes are performed."}


def _submit_legacy(root, identifier, session, steer=False, idle_only=False, claude_home=None, *, existing_only=False):
    if steer or idle_only:
        raise ValueError("Claude native candidate does not support steer or idle-only")
    session = _canonical_session(session)
    from src.runtime import messages
    if not existing_only:
        query = messages.handle(root, "wait", {"id": identifier, "timeout": 0})
        item = query.get("message")
        if query.get("status") != "received" or not item:
            raise ValueError("This message is not in the local inbox")
    notice_id = "wake-xdev-" + hashlib.sha256(f"claude\n{session}\n{identifier}".encode()).hexdigest()[:24]
    marker = f"[xdev external AI notice {notice_id}]"
    with ExitStack() as resources:
        db, previous = None, None
        needs_ledger = True
        if existing_only:
            try:
                (Path(root) / "state/claude-admissions.sqlite3").stat()
            except FileNotFoundError:
                needs_ledger = False
        if needs_ledger:
            db = resources.enter_context(closing(_admissions(root)))
            previous = db.execute("SELECT home,admitted FROM admissions WHERE session=? AND message_id=?",
                                  (session, identifier)).fetchone()
        found = effective_root(session, claude_home, in_delivery_process=True,
                               pinned_home=previous[0] if previous else None)
        home, registration, reason = found["home"], found["registration"], found["reason"]
        receipt = {"client": "claude", "session": session, "message_id": identifier,
                   "notice_id": notice_id, "claude_home": str(home) if home is not None else None,
                   "model_status": "unverified"}
        if home is None:
            if previous:
                return _unknown(receipt)
            if existing_only:
                return None
            if found["unverified_live"] and reason not in AMBIGUOUS_ROOT:
                reason = "live_registration_unverified_version"
            return _activation(receipt, reason)
        if previous and os.path.normcase(previous[0]) != os.path.normcase(str(home)):
            return _unknown(receipt, error_code="CLAUDE_HOME_CONFLICT")
        if previous and previous[1]:
            # Only a verified marker earns a receipt scope. The ledger alone
            # still suppresses replay if the original transcript has rotated.
            return {"ok": True, "status": "already_admitted", **receipt,
                    **(_trace_marker(home, session, marker) or {})}
        confirmed = _trace_marker(home, session, marker)
        if confirmed:
            try:
                if db is None:
                    db = resources.enter_context(closing(_admissions(root)))
                with db:
                    db.execute("INSERT INTO admissions(session,message_id,home,notice_id,admitted) VALUES(?,?,?,?,1) "
                               "ON CONFLICT(session,message_id) DO UPDATE SET admitted=1",
                               (session, identifier, str(home), notice_id))
            except (OSError, sqlite3.Error):
                if not existing_only:
                    raise
                return {"ok": True, "status": "already_admitted", **receipt, **confirmed,
                        "admission_ledger": "unverified", "retry_policy": "check_only_no_rewrite"}
            return {"ok": True, "status": "admitted", **receipt, **confirmed}
        if previous:
            return _unknown(receipt)
        if existing_only:
            return None
        if registration is None:
            return _activation(receipt, "live_registration_unverified_version" if found["unverified_live"]
                               else reason or "no_live_registration")
        with db:
            reserved = db.execute("INSERT OR IGNORE INTO admissions(session,message_id,home,notice_id) VALUES(?,?,?,?)",
                                  (session, identifier, str(home), notice_id)).rowcount
        if not reserved:
            return _unknown(receipt)
    from src.adapters.notices import body as notice_body
    notice = marker + " " + notice_body(item, identifier, "claude", session, claude_home)
    written = _write_bounded(registration, notice)
    confirmed = _trace_marker(home, session, marker)
    if confirmed:
        try:
            with closing(_admissions(root)) as db:
                with db:
                    db.execute("UPDATE admissions SET admitted=1 WHERE session=? AND message_id=?", (session, identifier))
        except sqlite3.Error:
            return _unknown(receipt, error_code="CLAUDE_ACK_PERSIST_UNVERIFIED", **written)
        return {"ok": True, "status": "admitted", **receipt, **confirmed}
    return _unknown(receipt, **written)


def observe_channel_receipt(root, directory, receipt, *, replayed=False):
    """Learn only from this exact locally selected event after the host's explicit read."""
    from src.adapters import official_channel, recipe_guidance, recipes
    try:
        request = official_channel._read(directory / "requests" / (receipt["notice_id"] + ".json"))
        instance = request.get("recipe_instance")
        if (any(request.get(k) != receipt.get(k) for k in ("schema", "client", "session", "notice_id", "message_id"))
                or request.get("recipe_policy") not in recipe_guidance.POLICIES
                or not isinstance(instance, str) or not re.fullmatch(r"[a-f0-9]{64}", instance)):
            return
        decision = recipes.record(root, "claude", receipt["session"], scope=RECIPE_SCOPE, baseline=BASELINE_RECIPE,
                                  observed=CHANNEL_RECIPE, accepted=True, instance=instance,
                                  message_id=receipt["message_id"], policy=request["recipe_policy"], replayed=replayed)
        return decision.get("recipe_state")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, sqlite3.Error):
        # Delivery remains acknowledged even if learning was unavailable.
        return "history_unavailable"


def channel_eligible(item, session, claude_home=None):
    """A physical Claude address may use Channels only for the original authorised queue."""
    if not item or claude_home or any(os.environ.get(key) for key in ROOT_VARIABLES):
        return False
    endpoint = item.get("recipient_endpoint") or {}
    return (item.get("recipient_endpoint_source") == "envelope"
            and endpoint.get("client") == "claude" and endpoint.get("session") == session
            and endpoint.get("delivery") == "queue" and not endpoint.get("claude_home"))


def registered_channel(root, session):
    from src.adapters import official_channel
    return official_channel.inspect_registered(root, "claude", session)


def _retired_delivery(session, identifier, *, queue_allowed, channel_retired, binding_uncertain):
    """Explain the remaining routes for this original letter without submitting it."""
    from src.adapters import recipe_guidance
    result = {"ok": False, "session": session, "message_id": identifier,
              "model_status": "unverified", "legacy_policy": "retired",
              "queue_eligible_for_letter": queue_allowed, "channel_policy": "retired" if channel_retired else "permitted"}
    if not queue_allowed or channel_retired:
        return {**result, "status": "requires_activation", "error_code": "CLAUDE_RECIPE_RETIRED",
                "diagnostic_code": "legacy_recipe_retired",
                "channel_registration": "not_checked",
                "next_action": "Review the local recipe selection and the delivery mode of this original letter.",
                "recipe_feedback": recipe_guidance.feedback("claude", session, identifier,
                    BASELINE_RECIPE, "unknown", "placement_not_supported")}

    # A channel registration alone says nothing about the separately observed
    # legacy host. Keep both facts for the recipient; only fixed reasons travel.
    try:
        found = effective_root(session, in_delivery_process=True)
        host = observed_legacy_readiness(found)
    except (OSError, ValueError):
        found = {}
        host = {"state": "incomplete", "reason": "discovery_incomplete"}
    host_reason = host.get("reason")
    if host_reason not in READINESS_DETAILS["reason"]:
        host_reason = None
    observation = {"state": host["state"]}
    if host_reason:
        observation["reason"] = host_reason
    registration = found.get("registration")
    if host["state"] == "ready" and isinstance(registration, dict) and registration.get("version") == VERSION:
        observation["host_version"] = VERSION
    result.update(host_check=observation, channel_registration="unverified" if binding_uncertain else "missing")
    reason = "receiver_not_registered"
    code = host_reason or "no_host_receiver"
    error = "CHANNEL_SESSION_BINDING_REQUIRED"
    expected, observed = CHANNEL_RECIPE, "missing-binding"
    status = "requires_receiver_binding"
    can_retry = True
    action = "Load the documented Channels receiver in the exact original chat and check this letter's ID."
    if binding_uncertain:
        code, reason, can_retry = "channel_binding_unverified", "profile_unverified", False
        error, observed = "CLAUDE_CHANNEL_REGISTRATION_UNVERIFIED", "unverified"
        action = "Resolve the exact chat's Channels registration on the receiving device, then check this letter's ID."
    elif host_reason == "live_registration_unverified_version":
        reason = "host_contract_changed"
        expected, observed = BASELINE_RECIPE, "unverified-live-version"
    elif host["state"] in ("incomplete", "ambiguous"):
        reason, can_retry = "profile_unverified", False
        action = "Verify the selected original chat and its documented receiver, then check this letter's ID."
    elif host_reason == "session_offline":
        status = "requires_activation"
        action = "Activate the original chat with its documented Channels receiver, then check this letter's ID."
    return {**result, "status": status, "error_code": error,
            "diagnostic_code": code, "next_action": action,
            "recipe_feedback": recipe_guidance.feedback("claude", session, identifier,
                expected, observed, reason, can_retry=can_retry)}


def submit(root, identifier, session, steer=False, idle_only=False, claude_home=None, *, allow_registered_channel=False):
    from src.adapters import official_channel, recipe_guidance, recipes
    if steer or idle_only:
        raise ValueError("Claude cannot verify steering or idle-only delivery")
    session = _canonical_session(session)
    pinned_profile = bool(claude_home or any(os.environ.get(key) for key in ROOT_VARIABLES))
    learning = {}

    with official_channel.delivery_lock(root, identifier, session, client="claude"):
        previous = official_channel.channel_prior(root, identifier, session, client="claude")
        if previous is not None:
            if previous.get("admission_evidence") == "official_channel_receipt_tool":
                reason = observe_channel_receipt(root, Path(root) / "state/official-channels/claude", previous, replayed=True)
                if reason:
                    learning["recipe_state"] = reason
            return {**previous, "backend_switch_blocked": True, **learning}
        # A profile override binds this address to a particular config root.
        # SessionStart identifies a chat, but cannot attest that root.
        prior_legacy = official_channel.legacy_prior(root, identifier, session, client="claude")
        if prior_legacy is not None and prior_legacy.get("status") == "unknown":
            return prior_legacy
        preferences = {}
        if not pinned_profile and prior_legacy is None:
            preferences = recipe_route_states(root, session)
            if preferences.get("recipe_state"):
                learning["recipe_state"] = preferences["recipe_state"]
            if learning.get("recipe_state") == "history_unavailable":
                try:
                    prior = _submit_legacy(root, identifier, session, existing_only=True)
                except (OSError, ValueError, sqlite3.Error):
                    return _unknown({"client": "claude", "session": session, "message_id": identifier},
                                    error_code="CLAUDE_PRIOR_RECEIPT_UNVERIFIED", **learning)
                if prior is not None:
                    return {**prior, **learning}
                diagnostic = recipe_guidance.feedback("claude", session, identifier,
                             None, None, "recipe_policy_unverified", can_retry=True)
                return {"ok": False, "status": "requires_activation", "submitted": False,
                        "client": "claude", "session": session, "message_id": identifier,
                        "model_status": "unverified", "error_code": "CLAUDE_RECIPE_POLICY_UNVERIFIED",
                        "diagnostic_code": "recipe_policy_unverified", "next_action": diagnostic["inspection_checklist"][0],
                        "recipe_feedback": diagnostic, **learning}
        channel_allowed = allow_registered_channel and not pinned_profile and prior_legacy is None
        receiver, binding_ambiguous = None, False
        use_channel = False
        if channel_allowed:
            channel_state = preferences["channel"]
            channel_allowed = channel_state != "retired"
            if channel_allowed:
                try:
                    receiver = registered_channel(root, session)
                except (OSError, ValueError):
                    binding_ambiguous = True
            use_channel = receiver and channel_state in ("canonical", "temporary")
        if not use_channel and preferences.get("legacy") == "retired":
            if not receiver:
                result = _retired_delivery(session, identifier, queue_allowed=allow_registered_channel,
                                           channel_retired=preferences["channel"] == "retired",
                                           binding_uncertain=binding_ambiguous)
                return {**result, **learning}
            use_channel = True
        if not use_channel:
            if prior_legacy is None:
                result = _submit_legacy(root, identifier, session, steer, idle_only, claude_home)
            else:
                result = _submit_legacy(root, identifier, session, steer, idle_only, claude_home,
                                        existing_only=True) or prior_legacy
            if result.get("evidence") == "original_trace_user_marker" and not pinned_profile:
                try:
                    decision = recipes.record(root, "claude", session, scope=RECIPE_SCOPE, baseline=BASELINE_RECIPE,
                                              observed=BASELINE_RECIPE, message_id=identifier, accepted=True,
                                              replayed=result.get("status") == "already_admitted")
                    if decision.get("recipe_state"):
                        learning["recipe_state"] = decision["recipe_state"]
                except (OSError, ValueError, sqlite3.Error):
                    learning["recipe_state"] = "history_unavailable"
            result = {**result, **learning}
            if result.get("status") != "requires_activation":
                return result
            diagnostic = result.get("diagnostic_code")
            if diagnostic in AMBIGUOUS_ROOT or binding_ambiguous:
                return result
            if not receiver:
                if diagnostic == "live_registration_unverified_version":
                    result["recipe_feedback"] = recipe_guidance.feedback("claude", session, identifier,
                        BASELINE_RECIPE, "unverified-live-version", "host_contract_changed", can_retry=channel_allowed)
                # A missing or sleeping receiver is only a reachability observation.
                return result
        # The stored endpoint permits queue delivery, the exact host is
        # registered, and neither backend has attempted this letter yet.
        result = official_channel._submit_locked(root, identifier, session, client="claude",
                         recipe_policy=recipe_guidance.policy_for("claude", session, identifier))
        return {**result, **learning}


if __name__ == "__main__":
    try:
        if sys.argv[1:] != ["--pipe-write"]:
            raise ValueError("Internal helper only")
        request = json.loads(sys.stdin.buffer.read(65537))
        answer = _worker(request)
        print(json.dumps(answer), flush=True)
    except BaseException:
        # Never serialize exception text or a key file/token to the parent.
        print('{"ok":false,"write_status":"unknown"}', flush=True)
        raise SystemExit(1)
