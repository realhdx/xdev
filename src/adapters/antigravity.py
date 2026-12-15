"""Original Antigravity conversations through an explicitly enabled native Sidecar.

Only the documented agentapi executable runs with the Sidecar's own inherited
environment. No upstream credential is read, copied, logged or returned. Native
submission is original-session admission; its busy/queue placement is unknown.
"""

import argparse
from concurrent.futures import Future
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import hmac
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import re
import secrets
import sqlite3
import subprocess
import tempfile
import threading
import time

from uuid import UUID


SCHEMA = "xdev.antigravity.native-sidecar.v1"
TIMEOUT = 10
MAX_BYTES = 65536
TRACE_TAIL_BYTES = 2 * 1024 * 1024
TRACE_LINE_BYTES = 1024 * 1024
READINESS_NATIVE_TIMEOUT = 1.5
READINESS_TIMEOUT = 1.8
READINESS_REFRESH = True
READINESS_DETAILS = {"reason": ("no_live_registration", "original_chat_out_of_scope", "receiver_probe_incomplete"),
                     "resolution": ("recent_exact_inspection",)}
RECIPE_SCOPE = "official-sidecar"
TRACE_IMMEDIATE = "trace-immediate-v1"
TRACE_DEFERRED = "trace-deferred-v1"


def _session(value):
    try:
        result = str(UUID(value))
    except (TypeError, ValueError, AttributeError) as error:
        raise ValueError("Supply the UUID of the existing Antigravity conversation") from error
    if result != value.lower():
        raise ValueError("Use a canonical existing conversation UUID")
    return result


def _read(path, limit=MAX_BYTES):
    path = Path(path)
    if path.is_symlink() or (os.name == "nt" and path.is_junction()) or path.stat().st_size > limit:
        raise ValueError("Invalid native Sidecar bridge document")
    return json.loads(path.read_text(encoding="utf-8"))


class _BridgeNotConnected(OSError):
    """The local connection failed before any request bytes could be sent."""


def _request(binding, payload, *, timeout=TIMEOUT * 2 + 3):
    # This RPC always addresses the authenticated local sidecar. A direct HTTP
    # connection consults no proxies, follows no redirects and loads no TLS trust store.
    data = json.dumps(payload, ensure_ascii=False).encode()
    connection = HTTPConnection("127.0.0.1", binding["port"], timeout=timeout)
    try:
        try:
            connection.connect()
        except OSError as exc:
            raise _BridgeNotConnected("Native loopback bridge is not connected") from exc
        connection.request("POST", "/rpc", data, {"Content-Type": "application/json", "X-Xdev-Auth": binding["token"]})
        response = connection.getresponse()
        if response.status != 200:
            raise OSError("Native loopback bridge rejected the request")
        raw = response.read(MAX_BYTES + 1)
    except HTTPException as exc:
        raise OSError("Invalid native loopback bridge response") from exc
    finally:
        connection.close()
    if len(raw) > MAX_BYTES:
        raise ValueError("Native Sidecar response too large")
    result = json.loads(raw)
    if not isinstance(result, dict) or result.get("schema") != SCHEMA:
        raise ValueError("Native Sidecar response schema mismatch")
    return result


def _binding(root, session):
    path = Path(root) / "state/antigravity-native/binding.json"
    try:
        binding = _read(path, 16384)
        if (not isinstance(binding, dict) or binding.get("schema") != SCHEMA
                or (session not in binding.get("sessions", []) and binding.get("scope") != "verified_project_roots")
                or type(binding.get("port")) is not int or not 1 <= binding["port"] <= 65535
                or type(binding.get("pid")) is not int
                or not re.fullmatch(r"[a-f0-9]{64}", binding.get("token", ""))):
            return None
        if os.name == "nt":
            from src.adapters.claude import _process
            identity = _process(binding["pid"])
            if not identity["same_user"] or identity["start"] != binding.get("process_start"):
                return None
        return binding
    except (OSError, ValueError, TypeError, RuntimeError):
        return None


def inspect(root, session):
    session = _session(session)
    binding = _binding(root, session)
    if binding is None:
        return {"ok": False, "status": "requires_activation", "client": "antigravity", "session": session}
    result = _request(binding, {"op": "inspect", "session": session})
    if result.get("session") != session or result.get("client") != "antigravity":
        return {"ok": False, "status": "binding_unverified", "client": "antigravity", "session": session}
    return result


def _registration_absent(root):
    try:
        (Path(root) / "state/antigravity-native/binding.json").lstat()
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def readiness(root, session, *, refresh=False):
    """Inspect just the authorized original chat. Never submit a notice or start a sidecar."""
    session = _session(session)
    unknown = {"state": "incomplete", "reason": "receiver_probe_incomplete"}
    binding = _binding(root, session)
    if binding is None:
        if _registration_absent(root):
            return {"state": "not_ready", "status": "requires_activation", "reason": "no_live_registration"}
        return unknown
    try:
        request = {"op": "inspect", "session": session, "readiness": True}
        if refresh:
            request["refresh"] = True  # Earlier sidecars ignore this and always inspect.
        result = _request(binding, request, timeout=READINESS_TIMEOUT)
    except (OSError, ValueError):
        return unknown
    if result.get("session") != session or result.get("client") != "antigravity":
        return unknown
    if (result.get("ok") is True and result.get("status") == "ready" and result.get("delivery_scope") == "original_session"
            and result.get("original_chat_verified") is True):
        if result.get("observation_source") == "recent_exact_inspection":
            return {"state": "ready", "resolution": "recent_exact_inspection"}
        return {"state": "ready"}
    if result.get("ok") is False and result.get("status") == "out_of_scope":
        return {"state": "not_ready", "status": "requires_receiver_binding", "reason": "original_chat_out_of_scope"}
    return unknown


def submit(root, identifier, session, steer=False, idle_only=False):
    if type(steer) is not bool or type(idle_only) is not bool or steer or idle_only:
        raise ValueError("Antigravity agentapi has no verified steer/idle-only contract; explicitly allow delayed native submission")
    session = _session(session)
    from src.runtime import messages
    query = messages.handle(root, "wait", {"id": identifier, "timeout": 0})
    item = query.get("message")
    if query.get("status") != "received" or not item:
        raise ValueError("This message is not in the local inbox")
    notice_id = "wake-xdev-" + hashlib.sha256(f"{session}\n{identifier}".encode()).hexdigest()[:24]
    receipt = {"client": "antigravity", "session": session, "message_id": identifier,
               "notice_id": notice_id, "model_status": "unverified", "delivery_mode": "queue",
               "delivery_scope": "original_session", "placement": "unverified"}
    binding = _binding(root, session)
    if binding is None:
        from src.adapters.recipe_guidance import feedback

        if not _registration_absent(root):
            return {**receipt, "ok": False, "status": "requires_receiver_binding", "send_attempted": False,
                    "error_code": "ANTIGRAVITY_BINDING_UNVERIFIED",
                    "recipe_feedback": feedback("antigravity", session, identifier, "exact-grant",
                                                "unverified", "profile_unverified", can_retry=True, root=root)}
        return {**receipt, "ok": False, "status": "requires_activation", "requires_activation": True, "send_attempted": False,
                "error_code": "ANTIGRAVITY_SIDECAR_NOT_ACTIVE",
                "recipe_feedback": feedback("antigravity", session, identifier, "active-sidecar",
                                            "missing-binding", "receiver_not_registered", can_retry=True, root=root)}
    from src.adapters.notices import body as notice_body
    notice = f"[xdev external AI notice {notice_id}, from device {json.dumps(item['from'])}] " + notice_body(item, identifier, "antigravity", session)
    payload = {"op": "notify", "session": session, "message_id": identifier, "notice_id": notice_id, "notice": notice}
    if item.get("envelope_version", 1) >= 2 and item.get("subject") is not None:
        from src.runtime.subjects import normalize_subject
        payload["subject"] = normalize_subject(item["subject"])
    try:
        result = _request(binding, payload)
        if any(result.get(key) != value for key, value in (("session", session), ("message_id", identifier),
                                                          ("notice_id", notice_id))):
            raise ValueError("Native Sidecar receipt target mismatch")
        # Older official sidecars use out_of_scope for a read-only project check.
        if (result.get("ok") is False and result.get("status") == "out_of_scope"
                and result.get("client") == "antigravity" and result.get("native_write_attempted") is False
                and result.get("error_code") == "ANTIGRAVITY_PROJECT_OR_CHAT_UNVERIFIED"
                and "outcome" not in result and not any(key in result for key in
                    ("submitted", "send_attempted", "native_write_confirmed", "native_submission_returned",
                     "session_accepted", "original_accepted", "current_turn_accepted"))):
            result.update(status="requires_receiver_binding", send_attempted=False)
        _learn_observation(root, session, identifier, result)
        return {**receipt, **result}
    except _BridgeNotConnected:
        return {**receipt, "ok": False, "status": "requires_activation", "send_attempted": False,
                "error_code": "ANTIGRAVITY_SIDECAR_NOT_ACTIVE"}
    except (OSError, ValueError, TimeoutError) as error:
        from src.adapters.recipe_guidance import feedback
        return {**receipt, "ok": False, "status": "unknown", "outcome": "unknown",
                "recipe_feedback": feedback("antigravity", session, identifier, "known-outcome", "unknown",
                                            "unclassified_receiver", root=root),
                "error_code": "ANTIGRAVITY_ADMISSION_UNVERIFIED", "error_class": type(error).__name__,
                "retry_policy": "reuse_same_message_and_notice_id_no_new_native_write"}


def _learn_observation(root, session, identifier, result):
    """Only learn from the trusted local sidecar's exact verified response."""
    template = result.pop("_trace_recipe", None)
    if result.get("error_code") == "ANTIGRAVITY_NATIVE_NOTICE_NOT_OBSERVED":
        from src.adapters.recipe_guidance import feedback

        result["recipe_feedback"] = feedback("antigravity", session, identifier, TRACE_IMMEDIATE,
                                              "receipt-pending", "exact_receipt_pending", root=root)
    elif result.get("status") == "unknown" or result.get("outcome") == "unknown":
        from src.adapters.recipe_guidance import feedback
        result["recipe_feedback"] = feedback("antigravity", session, identifier, "known-outcome", "unknown",
                                              "unclassified_receiver", root=root)
    if (template not in (TRACE_IMMEDIATE, TRACE_DEFERRED) or result.get("ok") is not True
            or result.get("status") not in ("admitted", "already_admitted")
            or result.get("client") != "antigravity" or result.get("delivery_scope") != "original_session"
            or result.get("native_write_confirmed") is not True
            or result.get("admission_evidence") != "native_original_session_notice"
            or not isinstance(result.get("native_notice"), dict)
            or result["native_notice"].get("kind") != "native_original_session_notice"):
        return
    from src.adapters import recipes
    from src.adapters.recipe_guidance import policy_for

    try:
        recorded = recipes.record(root, "antigravity", session, scope=RECIPE_SCOPE, baseline=TRACE_IMMEDIATE,
                                  observed=template, message_id=identifier, accepted=True,
                                  replayed=result["status"] == "already_admitted",
                                  policy=policy_for("antigravity", session, identifier))
        if recorded.get("recipe_state"):
            result["recipe_state"] = recorded["recipe_state"]
    except (OSError, sqlite3.Error, ValueError):
        # A receipt stays valid even when the optional local history cannot be updated.
        result["recipe_state"] = "history_unavailable"


def _native(executable, operation, *args, timeout=TIMEOUT):
    """A complete official CLI JSON frame settles this call, not child EOF."""
    received = queue.Queue()
    with tempfile.TemporaryFile() as stderr:
        child = subprocess.Popen([str(executable), "agentapi", operation, *args], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=stderr, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

        def read():
            try:
                while chunk := os.read(child.stdout.fileno(), 4096):
                    received.put(chunk)
                received.put(None)
            except OSError:
                received.put(None)

        threading.Thread(target=read, daemon=True).start()
        deadline, raw = time.monotonic() + timeout, b""
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("native agentapi deadline")
                try:
                    chunk = received.get(timeout=remaining)
                except queue.Empty as error:
                    raise TimeoutError("native agentapi deadline") from error
                if chunk is None:
                    raise RuntimeError("native agentapi ended without a JSON receipt")
                raw += chunk
                if len(raw) > MAX_BYTES:
                    raise ValueError("native agentapi result exceeds limit")
                try:
                    result = json.loads(raw)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(result, dict) or "response" not in result or result.get("error"):
                    raise RuntimeError("native agentapi rejected operation")
                return result
        finally:
            def cleanup():
                try:
                    if child.poll() is None:
                        child.kill()
                except OSError:
                    pass
                try:
                    child.stdout.close()
                except OSError:
                    pass
            threading.Thread(target=cleanup, daemon=True).start()


def _metadata_value(result):
    value = result.get("response")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _metadata_shape(result):
    value = _metadata_value(result)
    return {"response_type": "text" if isinstance(value, str) else type(value).__name__,
            "response_keys": sorted(value) if isinstance(value, dict) else [], "busy_observable": False}


def _root_metadata(result, session):
    """The native root ID also appears in child metadata, so verify parent and depth."""
    value = _metadata_value(result)
    conversation = value.get("conversationMetadata") if isinstance(value, dict) else None
    metadata = conversation.get("metadata") if isinstance(conversation, dict) else None
    if (not isinstance(metadata, dict) or metadata.get("rootConversationId") != session
            or metadata.get("parentConversationId") != ""
            or type(metadata.get("nestingDepth")) is not int or metadata["nestingDepth"] != 0):
        return None
    return metadata


def _project_for_root(result, session):
    project = (_root_metadata(result, session) or {}).get("projectId")
    return project if isinstance(project, str) and 0 < len(project) <= 256 and project.isprintable() else None


def _bind_projects(directory, executable, anchors):
    selected = {}
    for value in anchors:
        anchor = _session(value)
        if anchor in selected:
            continue
        project = _project_for_root(_native(executable, "get-conversation-metadata", anchor), anchor)
        if project is None:
            raise ValueError("The native host could not verify the selected root conversation and its project")
        selected[anchor] = project
    if not selected:
        return frozenset()
    # Pin the entire selection together. Prior pins protect against moved anchors;
    # only projects selected for this start authorize requests.
    with closing(sqlite3.connect(directory / "admissions.sqlite3", timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS project_scopes (anchor TEXT PRIMARY KEY, project TEXT NOT NULL)")
        for anchor, project in selected.items():
            db.execute("INSERT OR IGNORE INTO project_scopes VALUES (?,?)", (anchor, project))
            pinned = db.execute("SELECT project FROM project_scopes WHERE anchor=?", (anchor,)).fetchone()
            if pinned != (project,):
                raise ValueError("The anchor chat changed projects; select a root chat in the intended project")
    return frozenset(selected.values())


def _trace_notice(session, notice):
    """Observe the original native input only; never assistant/tool quotations."""
    target = Path.home() / ".gemini/antigravity/brain" / _session(session) / ".system_generated/logs/transcript.jsonl"
    for path in [target, *target.parents]:
        if path.is_symlink() or path.is_junction():
            return None
    try:

        identifier = re.search(r"wake-xdev-[a-f0-9]{24}", notice)
        if identifier is None:
            return None
        marker = identifier[0].encode("ascii")
        with target.open("rb") as stream:
            end = stream.seek(0, os.SEEK_END)
            start = max(0, end - TRACE_TAIL_BYTES)
            stream.seek(max(0, start - 1))
            if start and stream.read(1) != b"\n":
                # Only discard a partial first line. Limit reads even for a multi-GB line.
                stream.readline(TRACE_TAIL_BYTES)
            while stream.tell() < end:
                remaining = end - stream.tell()
                raw = stream.readline(min(TRACE_LINE_BYTES + 1, remaining))
                if not raw:  # Truncation after the size snapshot.
                    break
                if len(raw) > TRACE_LINE_BYTES:
                    if not raw.endswith(b"\n"):
                        stream.readline(min(TRACE_TAIL_BYTES, end - stream.tell()))
                    continue
                if marker not in raw:
                    continue
                try:
                    event = json.loads(raw)
                except (ValueError, UnicodeError, RecursionError):
                    continue
                if (isinstance(event, dict) and event.get("type") in ("USER_INPUT", "SYSTEM_MESSAGE")
                        and isinstance(event.get("content"), str) and notice in event["content"]):
                    index, stamp = event.get("step_index"), event.get("created_at")
                    return {"kind": "native_original_session_notice", "type": event["type"],
                            "step_index": index if type(index) is int and 0 <= index < 2**53 else None,
                            "created_at": stamp if isinstance(stamp, str) and re.fullmatch(
                                r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})?", stamp) else None}
    except OSError:
        pass
    return None


def _observe_submission(root, session, notice):
    observed = _trace_notice(session, notice)
    if observed is not None:
        return observed, TRACE_IMMEDIATE
    # A completed host call can precede its transcript flush. Only inspect the
    # same attributed notice again, within a fixed window. No second host write.
    delays = (0.15, 0.25, 0.40)
    if root is not None:
        from src.adapters import recipes

        try:
            plan = recipes.decide(root, "antigravity", session, scope=RECIPE_SCOPE,
                                  baseline=TRACE_IMMEDIATE, observed=TRACE_DEFERRED)
            if plan["matched"]:
                # On a host with known flush lag, coalesce the early file scans.
                delays = (0.45, 0.35)
        except (OSError, sqlite3.Error, ValueError):
            pass
    for delay in delays:
        time.sleep(delay)
        observed = _trace_notice(session, notice)
        if observed is not None:
            return observed, TRACE_DEFERRED
    return None, None


class _ReadinessCache:
    """One live sidecar's recent authorized inspections. Mail and native writes never use this cache."""

    TTL = 15.0
    MAX_ENTRIES = 64
    MAX_INFLIGHT = 4

    def __init__(self):
        self.recent = {}
        self.inflight = {}
        self.lock = threading.Lock()

    def inspect(self, key, refresh, observe):
        with self.lock:
            record = self.recent.pop(key, None)
            if record and not refresh and time.monotonic() < record[0]:
                self.recent[key] = record
                return {**record[1], "observation_source": "recent_exact_inspection",
                        "observation_max_age_seconds": self.TTL}
            future = self.inflight.get(key)
            leader = future is None
            if leader:
                if len(self.inflight) >= self.MAX_INFLIGHT:
                    raise TimeoutError("Other addressed readiness checks are active")
                future = self.inflight[key] = Future()
        if not leader:
            # Share this attempt, including a failure. A later call can inspect again.
            return future.result(timeout=READINESS_TIMEOUT)
        try:
            result = observe()
            with self.lock:
                if result.get("ok") is True and result.get("original_chat_verified") is True:
                    if len(self.recent) >= self.MAX_ENTRIES:
                        self.recent.pop(next(iter(self.recent)))
                    self.recent[key] = (time.monotonic() + self.TTL, result)
            future.set_result(result)
            return result
        except BaseException as error:
            future.set_exception(error)
            raise
        finally:
            with self.lock:
                self.inflight.pop(key, None)


def _inspect(executable, session, fixed_chat, projects, *, readiness):
    if readiness:
        result = _native(executable, "get-conversation-metadata", session, timeout=READINESS_NATIVE_TIMEOUT)
    else:
        result = _native(executable, "get-conversation-metadata", session)
    project = _project_for_root(result, session)
    if not fixed_chat and project not in projects:
        return {"ok": False, "status": "out_of_scope", "session": session, "client": "antigravity",
                "model_calls": 0, "error_code": "ANTIGRAVITY_PROJECT_OR_CHAT_UNVERIFIED"}
    return {"ok": True, "status": "ready", "session": session, "client": "antigravity",
            "model_calls": 0, "native_api": "agentapi get-conversation-metadata",
            "delivery_scope": "original_session", "original_chat_verified": _root_metadata(result, session) is not None,
            "placement": "unverified", **_metadata_shape(result)}


def _handle(directory, executable, sessions, payload, *, projects=(), recipe_root=None, readiness_cache=None):
    if not isinstance(payload, dict):
        raise ValueError("Supply one native Sidecar request object")
    session = _session(payload.get("session"))
    fixed_chat = session in sessions
    if not fixed_chat and not projects:
        raise ValueError("Conversation is not explicitly bound to this native Sidecar")
    if payload.get("op") == "inspect":
        readiness = payload.get("readiness") is True
        if not readiness or readiness_cache is None:
            return _inspect(executable, session, fixed_chat, projects, readiness=readiness)
        # The bridge authenticates each request. Scope changes can never hit a previous key.
        key = (session, frozenset(sessions), frozenset(projects))
        return readiness_cache.inspect(key, payload.get("refresh") is True,
                                       lambda: _inspect(executable, session, fixed_chat, projects, readiness=True))
    if payload.get("op") != "notify":
        raise ValueError("Unsupported native Sidecar operation")
    identifier, notice_id, notice = (payload.get(key) for key in ("message_id", "notice_id", "notice"))
    expected = "wake-xdev-" + hashlib.sha256(f"{session}\n{identifier}".encode()).hexdigest()[:24]
    if (not isinstance(identifier, str) or not 1 <= len(identifier) <= 128 or notice_id != expected
            or not isinstance(notice, str) or len(notice) > 8192 or notice_id not in notice):
        raise ValueError("Invalid attributed exact-message notice")
    title = "Xdev external AI notice"
    if "subject" in payload:
        from src.adapters.notices import INTENT_LABELS, message_lead
        from src.runtime.subjects import normalize_subject

        subject = payload["subject"]
        # Older senders put intent in the notice only. Match an exact wire lead
        # including the message ID, keeping the original bytes for deduplication.
        header, _, content = notice.partition("] ")
        if (normalize_subject(subject) != subject
                or not header.startswith(f"[xdev external AI notice {notice_id}, from device ")
                or not any(content.startswith(message_lead(subject, intent, identifier))
                           for intent in (None, *INTENT_LABELS))):
            raise ValueError("Invalid native title or mismatch with the stored notice subject")
        title = subject
    digest = hashlib.sha256(notice.encode()).hexdigest()
    receipt = {"session": session, "client": "antigravity", "message_id": identifier,
               "notice_id": notice_id, "delivery_scope": "original_session", "placement": "unverified",
               "delivery_mode": "queue", "model_status": "unverified"}
    if not fixed_chat:
        # Verify the address and authorized project before reserving this ID. A read-only failure is retryable.
        try:
            metadata = _native(executable, "get-conversation-metadata", session)
        except (OSError, ValueError, RuntimeError, TimeoutError):
            return {**receipt, "ok": False, "status": "requires_activation",
                    "error_code": "ANTIGRAVITY_METADATA_UNAVAILABLE", "native_write_attempted": False}
        if _project_for_root(metadata, session) not in projects:
            return {**receipt, "ok": False, "status": "out_of_scope",
                    "error_code": "ANTIGRAVITY_PROJECT_OR_CHAT_UNVERIFIED", "native_write_attempted": False}
    with closing(sqlite3.connect(directory / "admissions.sqlite3", timeout=5)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS admissions (session TEXT,message_id TEXT,digest TEXT,state TEXT,evidence TEXT,PRIMARY KEY(session,message_id))")
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT digest,state,evidence FROM admissions WHERE session=? AND message_id=?", (session, identifier)).fetchone()
        if old:
            if old[0] != digest:
                raise ValueError("The same notification ID already reserves a different payload")
            observed = json.loads(old[2]) if old[2] else _trace_notice(session, notice)
            template = observed.pop("_trace_recipe", None) if observed else None
            first_at = observed.pop("_first_admitted_at", None) if observed else None
            accepted = old[1] == "accepted" or observed is not None
            if accepted and old[1] != "accepted":
                first_at = first_at or (observed.get("created_at") if isinstance(observed, dict) else None)
                stored_obs = {**observed, **({"_first_admitted_at": first_at} if first_at else {})}
                db.execute("UPDATE admissions SET state='accepted',evidence=? WHERE session=? AND message_id=?",
                           (json.dumps(stored_obs), session, identifier))
                db.commit()
            return {**receipt, "ok": accepted, "status": "already_admitted" if accepted else "unknown",
                    "replayed": True, "repeat_suppressed": True,
                    "native_write_confirmed": accepted,
                    "admission_evidence": "native_original_session_notice" if accepted else "unverified",
                    "native_notice": observed,
                    **({"first_admitted_at": first_at} if first_at is not None else {}),
                    **({"_trace_recipe": template} if template is not None else {}),
                    **({} if accepted else {"outcome": "unknown",
                                            "error_code": "ANTIGRAVITY_NATIVE_NOTICE_NOT_OBSERVED",
                                            "retry_policy": "inspect_same_notice_only_no_native_resend"})}
        db.execute("INSERT INTO admissions VALUES (?,?,?,'unknown',NULL)", (session, identifier, digest))
        db.commit()
    if fixed_chat:
        try:
            _native(executable, "get-conversation-metadata", session)
        except (OSError, ValueError, RuntimeError, TimeoutError):
            # Only this invocation inserted the row above. Release it only if
            # no independent evidence has superseded it and no native write began.
            with closing(sqlite3.connect(directory / "admissions.sqlite3", timeout=5)) as db, db:
                released = db.execute(
                    "DELETE FROM admissions WHERE session=? AND message_id=? AND digest=? AND state='unknown'",
                    (session, identifier, digest)).rowcount
            if released:
                return {**receipt, "ok": False, "status": "requires_activation", "send_attempted": False,
                        "native_write_attempted": False, "error_code": "ANTIGRAVITY_METADATA_UNAVAILABLE"}
            return {**receipt, "ok": False, "status": "unknown", "outcome": "unknown"}
    try:
        response = _native(executable, "send-message", "--title=" + title, session, notice)
        if response.get("response") is None:
            raise ValueError("native API supplied no admission receipt")
        observed, template = _observe_submission(recipe_root, session, notice)
        if observed is None:
            return {**receipt, "ok": False, "status": "unknown", "outcome": "unknown",
                    "native_submission_returned": True, "native_write_confirmed": False,
                    "admission_evidence": "unverified", "error_code": "ANTIGRAVITY_NATIVE_NOTICE_NOT_OBSERVED",
                    "retry_policy": "inspect_same_notice_only_no_native_resend"}
        first_at = (observed.get("created_at") if isinstance(observed, dict) else None) or datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        with closing(sqlite3.connect(directory / "admissions.sqlite3", timeout=5)) as db:
            db.execute("UPDATE admissions SET state='accepted',evidence=? WHERE session=? AND message_id=?",
                       (json.dumps({**observed, "_trace_recipe": template, "_first_admitted_at": first_at}), session, identifier))
            db.commit()
        return {**receipt, "ok": True, "status": "admitted", "native_write_confirmed": True,
                "native_api": "agentapi send-message", "admission_evidence": "native_original_session_notice",
                "native_notice": observed, "_trace_recipe": template}
    except (OSError, ValueError, RuntimeError, TimeoutError) as error:
        return {**receipt, "ok": False, "status": "unknown", "outcome": "unknown",
                "native_write_confirmed": False, "error_class": type(error).__name__,
                "error_code": "ANTIGRAVITY_NATIVE_ADMISSION_UNVERIFIED"}


def _start_token():
    if os.name != "nt":
        return str(os.getpid())
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
    times = [wintypes.FILETIME() for _ in range(4)]
    if not kernel.GetProcessTimes(kernel.GetCurrentProcess(), *[ctypes.byref(x) for x in times]):
        raise ctypes.WinError(ctypes.get_last_error())
    return str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)


def _prepare_bridge(directory):
    marker = directory / ".xdev-owned.json"
    if not directory.exists():
        parent_marker = directory.parent.parent / ".xdev-install.json"
        if _read(parent_marker) != {"app": "CrossDeviceCollab", "schema": 1}:
            raise ValueError("Initialize the Antigravity receiver under the selected xdev installation")
        directory.mkdir()
        marker.write_text(json.dumps({"kind": "antigravity-native", "version": 1}), encoding="utf-8")
    if marker.is_symlink() or (os.name == "nt" and marker.is_junction()) or not marker.is_file():
        raise ValueError("Sidecar bridge ownership marker is missing")


def sidecar(directory, executable, sessions, *, project_of=None):
    directory, executable = Path(directory), Path(executable)
    if (not directory.is_absolute() or directory.name != "antigravity-native" or directory.parent.name != "state"
            or not executable.is_absolute() or executable.name.lower() != "language_server.exe"):
        raise ValueError("Use the configured native Sidecar's dedicated paths")
    for item in [directory, *directory.parents]:
        if item.is_symlink() or item.is_junction():
            raise ValueError("Linked bridge paths are not allowed")
    # These are this process's native inherited plumbing; never export their values.
    if not os.environ.get("ANTIGRAVITY_LS_ADDRESS") or not os.environ.get("ANTIGRAVITY_CSRF_TOKEN"):
        raise RuntimeError("Launch the receiver as an explicitly enabled native Sidecar")
    _prepare_bridge(directory)
    sessions = list(dict.fromkeys(_session(value) for value in sessions or ()))
    anchors = [project_of] if isinstance(project_of, str) else (project_of or ())
    projects = _bind_projects(directory, executable, anchors)
    if not sessions and not projects:
        raise ValueError("Select at least one existing conversation or its project")
    token = secrets.token_hex(32)

    readiness_cache = _ReadinessCache()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            size = int(self.headers.get("Content-Length", "0"))
            if (self.path != "/rpc" or not hmac.compare_digest(self.headers.get("X-Xdev-Auth", ""), token)
                    or not 0 < size <= MAX_BYTES):
                self.send_error(403)
                return
            self.connection.settimeout(3)
            try:
                payload = json.loads(self.rfile.read(size))
                result = _handle(directory, executable, sessions, payload, projects=projects,
                                 recipe_root=directory.parent.parent, readiness_cache=readiness_cache)
            except (OSError, ValueError, RuntimeError, TypeError, TimeoutError) as error:
                result = {"ok": False, "status": "rejected", "error_class": type(error).__name__}
            raw = json.dumps({"schema": SCHEMA, **result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    binding = {"schema": SCHEMA, "pid": os.getpid(), "process_start": _start_token(),
               "port": server.server_port, "token": token, "sessions": sessions,
               "native_parent_pid": os.getppid(), "created_at": datetime.now(timezone.utc).isoformat()}
    if projects:
        binding["scope"] = "verified_project_roots"
    binding_path = directory / "binding.json"
    binding_path.write_text(json.dumps(binding), encoding="utf-8")
    print(json.dumps({"status": "ready", "schema": SCHEMA, "model_requests": 0}), flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        try:
            if _read(binding_path).get("pid") == os.getpid():
                binding_path.unlink()
        except (OSError, ValueError):
            pass


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--bridge", type=Path, required=True)
    parser.add_argument("--agentapi", type=Path, required=True)
    parser.add_argument("--session", action="append", help="Allow this exact chat (repeatable; may be combined with --project-of)")
    parser.add_argument("--project-of", action="append", metavar="ROOT_CHAT_ID",
                        help="Allow verified root chats in this chat's project (repeatable; may be combined with --session)")
    args = parser.parse_args(argv)
    if not args.session and not args.project_of:
        parser.error("select at least one --session or --project-of")
    sidecar(args.bridge, args.agentapi, args.session, project_of=args.project_of)


if __name__ == "__main__":
    # The supported direct-script entry uses python -I, including on older installs.
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    main()
