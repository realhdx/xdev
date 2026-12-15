"""Claude native pipe route as a learned parallel route (P2).

The legacy route (claude.py) still writes only to a pinned 2.1.325 registration, unchanged. This module adds the
same native named-pipe write for any other claude-code x.y.z, admitted as data (claude_engine_versions): a live
registration with peerProtocol 1 and a claude-code/<x.y.z>/<12hex>/claude.exe image is a candidate, registered and
tried inside the very send that meets it; verified admissions promote it through the recipe store.

Kept invariants (same checks as the legacy writer, reused from claude.py): same user SID, live process whose
creation time equals the registration's procStart, the same pidDomain, the pipe name whitelist, the key file bound
to that pipe name, the pipe server's PID equal to the registered PID right before the write, the key read only in a
bounded -I -B -X utf8 helper and never returned, and at most one write per letter (write ledger, plus the legacy
admissions ledger is honoured). The pipe carries only the fixed-format new-mail notice (sender, subject, letter ID,
how to read it) built from envelope fields; the letter body is never injected. No permission mode is ever asserted
for the sender: when the target bypasses prompts and its effective crossSessionInbound is not "accept", nothing is
written and the result says held_by_recipient_policy with the engine's cause and the remedy.

Coordination with the file-hook routes (P1): the pipe takes the same claim on the letter's hook notice row before it
writes (commit first), so the reminder reaches the model at most once; the claim is given back only when the pipe
certainly did not deliver (nothing written, or the engine's own record shows the note refused or expired).
"""
from contextlib import closing
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time


ROUTE = "native_pipe"
LEDGER_ROUTE = "native-pipe"
ADMITTED_ROUTE = "native-pipe-admitted"
MARKER_HEAD = "[xdev external AI notice "
WRITE_TIMEOUT = 8
ADMISSION_WAIT_SECONDS = 2.5
ADMISSION_POLL_SECONDS = 0.25
HOOK_GRACE_SECONDS = 30
MAX_HOMES = 64
MAX_REGISTRATIONS = 1024
MAX_PROJECT_DIRS = 4096
ACTIVATION_REASONS = frozenset({"no_live_registration", "session_offline", "live_registration_unverified_version"})
# The notice is built from these envelope fields only; "text" and every other body field never reach it.
NOTICE_FIELDS = ("envelope_version", "from", "to", "sender_endpoint", "sender_identity_source", "recipient_identity",
                 "subject", "communication_intent")
STATUSES = ("admitted", "written_unverified", "write_unverified", "held_by_recipient_policy", "engine_held",
            "engine_refused", "engine_expired", "not_written", "not_attempted", "deferred_to_hook",
            "reminded_by_hook_route", "already_written")
UNSETTLED = ("reserved", "written_unverified", "write_unverified", "engine_held")
_WRITE_STARTED = False


# ---------------------------------------------------------------- transcripts and roots

def transcript_paths(home, session):
    """Bounded search by session uuid: <home>/projects/<any>/<uuid>.jsonl, projects/session first. No links."""
    name = str(session) + ".jsonl"
    projects = Path(home) / "projects"
    candidates = [projects / "session" / name]
    try:
        if projects.is_dir() and not projects.is_symlink():
            with os.scandir(projects) as entries:
                for count, entry in enumerate(entries):
                    if count >= MAX_PROJECT_DIRS:
                        break
                    if entry.name != "session" and entry.is_dir(follow_symlinks=False):
                        candidates.append(Path(entry.path) / name)
    except OSError:
        pass
    found = []
    for path in candidates:
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400:
            found.append(path)
    return found


def _enrolled_homes(root):
    from src.adapters import claude_file_hook
    try:
        db = claude_file_hook._profile_db(root, write=False)
        if db is None:
            return []
        with closing(db):
            rows = db.execute("SELECT raw_home FROM opted_profiles WHERE enabled=1 ORDER BY updated_at DESC LIMIT ?",
                              (MAX_HOMES,)).fetchall()
    except Exception:
        return []
    return [Path(r[0]) for r in rows if isinstance(r[0], str) and r[0]]


def homes(root, session, claude_home=None):
    """(homes, incomplete): the address's claude_home; else this process's override (as the legacy route); else the
    home the file hook registered this chat in; else the default homes plus every enrolled hook profile."""
    from src.adapters import claude, claude_file_hook
    if claude_home:
        return [claude._home(claude_home)], False
    override = next((os.environ[k] for k in claude._env_root_variables(session) if os.environ.get(k)), None)
    if override:
        return [claude._home(override)], False
    try:
        slot = claude_file_hook.lookup_slot(root, session, None, in_delivery_process=True, allow_merge=False)
    except Exception:
        slot = {}
    if slot.get("state") == "ready" and slot.get("raw_home") and not slot.get("dir_missing"):
        return [Path(slot["raw_home"])], False
    defaults, incomplete = claude._candidate_homes()  # C: includes numeric and named (org-*) account slots
    unique = {}
    for home in [*defaults, *_enrolled_homes(root)]:
        unique.setdefault(os.path.normcase(str(home)), Path(home))
    # C: a cut list is reported as incomplete discovery, never silently shortened.
    return list(unique.values())[:MAX_HOMES], incomplete or len(unique) > MAX_HOMES


def _inspect(home, directory, metadata, session):
    """("live", entry) | ("refused", facts) | None for one sessions/<pid>.json. The key file is never opened here."""
    from src.adapters import claude, claude_engine_versions as versions
    stem = metadata.stem
    if not stem.isascii() or not stem.isdigit():
        return None
    try:
        claude._regular(metadata, 32768)
        row = json.loads(metadata.read_text(encoding="utf-8-sig"))
        if not isinstance(row, dict) or row.get("sessionId") != session:
            return None
        pid = int(stem)
        if pid <= 0 or stem != str(pid) or row.get("pid") != pid:
            return None
        process = claude._process(pid)
        if not process or not process["same_user"]:
            return None
        start = row.get("procStartFt", row.get("procStart"))
        if not isinstance(start, str) or start != process["start"]:
            return None
        if row.get("pidDomain") != process["pid_domain"]:
            return None
        verdict = versions.classify(row, process["image"])
        if verdict["class"] == "refused":
            return "refused", {"home": str(home), "version": verdict["version"], "reason": verdict["reason"]}
        try:
            canonical = claude._pipe_name(row.get("messagingSocketPath"))
            key = directory / f"{pid}.{hashlib.sha256(canonical.encode()).hexdigest()}.key"
            claude._regular(key, 4096)  # existence and shape only; contents are read by the bounded writer
        except (OSError, ValueError):
            return "refused", {"home": str(home), "version": verdict["version"], "reason": "pipe_unpublished"}
        registration = {"metadata": str(metadata), "key_file": str(key), "pipe": row["messagingSocketPath"],
                        "pid": pid, "start": start, "pid_domain": process["pid_domain"], "session": session,
                        "home": str(home), "version": verdict["version"], "peer_protocol": 1}
        cwd = row.get("cwd")
        return "live", {"registration": registration, "class": verdict["class"], "pe_version": verdict["pe_version"],
                        "cwd": cwd if isinstance(cwd, str) and len(cwd) <= 4096 else None}
    except (OSError, ValueError, TypeError, KeyError):
        return None


def scan(root, session, claude_home=None):
    """Read-only discovery of this chat's live registrations under every root above."""
    home_list, incomplete = homes(root, session, claude_home)
    live, refused = [], []
    for home in home_list:
        directory = Path(home) / "sessions"
        try:
            if not directory.is_dir() or directory.is_symlink():
                continue
            entries = list(islice(directory.glob("*.json"), MAX_REGISTRATIONS + 1))
        except OSError:
            incomplete = True
            continue
        if len(entries) > MAX_REGISTRATIONS:
            incomplete = True
            continue
        for metadata in entries:
            found = _inspect(Path(home), directory, metadata, session)
            if found and found[0] == "live":
                live.append(found[1])
            elif found:
                refused.append(found[1])
    return {"live": live, "refused": refused, "incomplete": incomplete}


# ---------------------------------------------------------------- the fixed notice and the bounded writer

def notice_id_for(session, identifier):
    return "wake-xdev-" + hashlib.sha256(f"claude\n{session}\n{identifier}".encode()).hexdigest()[:24]


def fixed_notice(item, identifier, session, claude_home=None):
    """The only text the pipe carries: marker + the fixed new-mail template over envelope fields (never the body)."""
    from src.adapters import notices
    envelope = {field: item[field] for field in NOTICE_FIELDS if field in item}
    return (f"{MARKER_HEAD}{notice_id_for(session, identifier)}] "
            + notices.body(envelope, identifier, "claude", session, claude_home))


def frames(token, session, notice):
    """auth + user, exactly as the legacy writer; never a permission-mode assertion for the sender."""
    return [{"type": "auth", "token": token},
            {"type": "user", "session_id": session, "message": {"role": "user", "content": notice}}]


def _rescan(expected):
    home, metadata = Path(expected["home"]), Path(expected["metadata"])
    if metadata.parent != home / "sessions":
        raise ValueError("Claude registration path changed")
    found = _inspect(home, home / "sessions", metadata, expected["session"])
    if not found or found[0] != "live":
        raise ValueError("Claude registration changed before write")
    return found[1]["registration"]


def _worker(request):
    """Inside the bounded helper: re-verify, read the published key, bind the pipe server PID, write once."""
    global _WRITE_STARTED
    from src.adapters import claude
    expected, notice = request["registration"], request["notice"]
    if not isinstance(notice, str) or not notice.startswith(MARKER_HEAD) or len(notice) > 16384:
        raise ValueError("Only the fixed notice can be written")
    current = _rescan(expected)
    if current != expected:
        raise ValueError("Claude registration changed before write")
    token = claude._peer_token(current)
    wire = ("\n".join(json.dumps(f, ensure_ascii=False) for f in frames(token, current["session"], notice))
            + "\n").encode("utf-8")
    with claude._open_pipe(current) as pipe:
        view = memoryview(wire)
        while view:
            _WRITE_STARTED = True
            written = pipe.write(view)
            if not written:
                raise OSError("Incomplete Claude pipe write")
            view = view[written:]
    return {"ok": True, "write_status": "written_unverified"}


def _write(registration, notice):
    """written_unverified | not_written (certain: nothing reached the pipe) | write_unverified."""
    payload = json.dumps({"registration": registration, "notice": notice}).encode("utf-8")
    try:
        done = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()), "--pipe-write"],
                              input=payload, capture_output=True, timeout=WRITE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return "write_unverified"
    except OSError:
        return "not_written"
    try:
        answer = json.loads(done.stdout.decode("utf-8"))
    except (ValueError, UnicodeError):
        answer = {}
    status = answer.get("write_status") if isinstance(answer, dict) else None
    if done.returncode == 0 and status == "written_unverified":
        return "written_unverified"
    return "not_written" if status == "not_written" else "write_unverified"


# ---------------------------------------------------------------- the shared claim with the hook routes

def _claim(root, session, seq, identifier, instance):
    """Commit-first claim on the letter's hook notice rows. no_hook_row when the letter has none (only the pipe)."""
    from src.adapters import claude_file_hook, claude_hook_state
    base = {"seq": seq}
    if not (Path(root) / "state" / "messages.sqlite3").is_file():
        return {**base, "state": "no_hook_row"}
    with closing(claude_file_hook._mailbox_db(root, write=True, deadline=time.monotonic() + 2.0)) as db, db:
        now = time.time()
        rows = db.execute("SELECT slot, announced, announcing_token, announcing_at, COALESCE(announce_count,0), "
                          "last_announced_instance FROM claude_file_hook_notices WHERE session=? AND seq=?",
                          (session, seq)).fetchall()
        if any(r[1] for r in rows):
            return {**base, "state": "already_reminded"}
        if any(r[2] and r[3] and now - float(r[3]) <= claude_file_hook.ANNOUNCING_CLAIM_TTL for r in rows):
            return {**base, "state": "in_flight"}
        # R06 (refute3 B1): a newer letter for this chat that had already arrived makes this one swept up, not
        # reminded by its own arrival.
        newest = claude_hook_state.newest_letter(db, session)
        if rows:
            db.execute("UPDATE claude_file_hook_notices SET announced=1, announce_count=COALESCE(announce_count,0)+1, "
                       "last_announced_instance=?, announcing_token=NULL, announcing_at=NULL WHERE session=? AND seq=?",
                       (instance, session, seq))
        claude_hook_state.log_announcements(db, session, [(seq, identifier)], LEDGER_ROUTE, instance, now,
                                            trigger_seq=max(int(seq), newest or 0))
    return {**base, "state": "claimed" if rows else "no_hook_row",
            "rows": [{"slot": r[0], "count": int(r[4]), "instance": r[5]} for r in rows]}


def _release(root, session, claim, instance, *, identifier=None, claude_home=None, signal_kind="resignal"):
    """Give the claim back after a certain non-delivery, then signal the hook routes again.

    R06 (F3): signal_kind 'arrival' only while the letter's own send is still running (the pipe found the non-delivery
    within that send); a give-back on a later check is a re-signal, which never makes a claim an arrival."""
    from src.adapters import claude_file_hook
    if not isinstance(claim, dict) or claim.get("state") not in ("claimed", "no_hook_row"):
        return False
    seq = claim.get("seq")
    with closing(claude_file_hook._mailbox_db(root, write=True, deadline=time.monotonic() + 2.0)) as db, db:
        for row in claim.get("rows") or ():
            db.execute("UPDATE claude_file_hook_notices SET announced=0, announce_count=?, last_announced_instance=? "
                       "WHERE session=? AND seq=? AND slot=? AND announced=1 AND last_announced_instance IS ?",
                       (row["count"], row["instance"], session, seq, row["slot"], instance))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='claude_hook_announcements'").fetchone():
            db.execute("DELETE FROM claude_hook_announcements WHERE session=? AND seq=? AND route=?",
                       (session, seq, LEDGER_ROUTE))
    if claim.get("rows") and identifier:
        try:
            claude_file_hook.deliver_notice_only(root, identifier, session, claude_home=claude_home, touch_pulse=True,
                                                 signal_kind=signal_kind)
        except Exception:
            pass
    return True


def _log_admitted(root, session, seq, identifier, instance):
    from src.adapters import claude_file_hook, claude_hook_state
    try:
        with closing(claude_file_hook._mailbox_db(root, write=True, deadline=time.monotonic() + 2.0)) as db, db:
            claude_hook_state.log_announcements(db, session, [(seq, identifier)], ADMITTED_ROUTE, instance)
    except Exception:
        pass


def pipe_reminded(root, session, identifier):
    """True when the pipe route claimed this letter's reminder (for routes added later, such as default mail hooks)."""
    from src.adapters import claude_engine_versions as versions
    row = versions.write_row(root, session, identifier)
    return bool(row and row["status"] not in ("not_written", "engine_refused", "engine_expired"))


# ---------------------------------------------------------------- one attempt

def _letter(root, identifier):
    from src.runtime import messages
    item = messages.handle(root, "wait", {"id": identifier, "timeout": 0}).get("message") or {}
    if (not item or item.get("withdrawn_at") or item.get("read_at") or item.get("kind") == "receipt"
            or not isinstance(item.get("seq"), int)):
        return None
    return item


def _age(received_at):
    from datetime import datetime, timezone
    try:
        stamp = datetime.fromisoformat(str(received_at).replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamp).total_seconds()


def _legacy_written(root, session, identifier):
    from src.adapters import official_channel
    prior = official_channel.legacy_prior(root, identifier, session, client="claude")
    return prior is not None


def _admission(home, session, marker, wait):
    from src.adapters import claude
    deadline = time.monotonic() + max(0.0, wait)
    while True:
        found = claude._trace_marker(Path(home), session, marker)
        if found or time.monotonic() >= deadline:
            return found
        time.sleep(ADMISSION_POLL_SECONDS)


def _evidence(root, identifier, session, claude_home, write, out, *, wait, release=True, fresh=False):
    """After a write: the original transcript's marker (verified admission), else the engine's own record."""
    from src.adapters import claude_engine_versions as versions, claude_inbound_policy as inbound
    scope, version, home = write["scope"], write["version"], Path(write["home"])
    notice_id, instance, claim = write["notice_id"], write["instance"], write.get("claim") or {}
    confirmed = _admission(home, session, f"{MARKER_HEAD}{notice_id}]", wait)
    if confirmed:
        versions.set_write(root, session, identifier, "admitted")
        decision = versions.record_admission(root, scope, version, session, identifier, instance) or {}
        versions.note_outcome(root, scope, version, "admitted")
        if isinstance(claim.get("seq"), int):
            _log_admitted(root, session, claim["seq"], identifier, instance)
        learned = versions.learned_state(root, scope, version, session)["learned"]
        return {**out, "status": "admitted", "evidence": "original_trace_user_marker", "learned": learned,
                **({"timestamp": confirmed["timestamp"]} if confirmed.get("timestamp") else {}),
                **({"promoted": True} if decision.get("promoted") else {})}
    record = inbound.engine_record(home, session, notice_id)
    state = record.get("engine_record")
    if state in ("refused", "expired"):
        status = "engine_" + state
        versions.set_write(root, session, identifier, status)
        versions.note_outcome(root, scope, version, status, record.get("cause"))
        released = bool(release and _release(root, session, claim, instance, identifier=identifier,
                                             claude_home=claude_home,
                                             signal_kind="arrival" if fresh else "resignal"))
        return {**out, "status": status, **record, "claim_released": released}
    if state == "held":
        versions.set_write(root, session, identifier, "engine_held")
        versions.note_outcome(root, scope, version, "engine_held", record.get("cause"))
        remedy = ("organization_or_repository_policy" if record.get("cause") in ("managed-setting", "repo-setting")
                  else "enable_xdev_reception")
        return {**out, "status": "engine_held", **record, "remedy": remedy}
    status = (write["status"] if write["status"] in ("written_unverified", "write_unverified", "engine_held")
              else "write_unverified")
    return {**out, "status": status, **record}


def _attempt(root, identifier, session, claude_home, *, mode, hook_result=None):
    from src.adapters import claude_engine_versions as versions, claude_file_hook, claude_inbound_policy as inbound
    out = {"route": ROUTE, "mode": mode}
    prior = versions.write_row(root, session, identifier)
    if prior:
        out.update(engine_version=prior["version"], notice_id=prior["notice_id"], rechecked=True)
        if prior["status"] == "admitted":
            return {**out, "status": "admitted", "evidence": "original_trace_user_marker"}
        if prior["status"] in ("engine_refused", "engine_expired"):
            return {**out, "status": prior["status"]}
        return _evidence(root, identifier, session, claude_home, prior, out, wait=0)
    found = scan(root, session, claude_home)
    if found["incomplete"] and not claude_home:
        return {**out, "status": "not_attempted", "reason": "discovery_incomplete"}
    live = found["live"]
    if not live:
        refused = found["refused"][0] if found["refused"] else None
        if refused and refused.get("version"):
            scope = versions.profile_scope(root, refused["home"])
            versions.note_outcome(root, scope, refused["version"], "refused", refused["reason"], attempt=False)
        return {**out, "status": "not_attempted", "reason": refused["reason"] if refused else "no_live_registration",
                **({"engine_version": refused["version"]} if refused and refused.get("version") else {})}
    if len(live) > 1:
        return {**out, "status": "not_attempted", "reason": "ambiguous_live_registration"}
    entry = live[0]
    registration = entry["registration"]
    version, home = registration["version"], Path(registration["home"])
    scope = versions.profile_scope(root, home)
    registered_now = entry["class"] == "candidate" and versions.note_version(root, scope, version) == "new"
    if registered_now:
        versions.note_outcome(root, scope, version, "registered_candidate", attempt=False)
    learned = versions.learned_state(root, scope, version, session)
    out.update(engine_version=version, learned=learned["learned"], **({"registered_now": True} if registered_now else {}))
    if learned["learned"] in ("refused", "unverified"):
        return {**out, "status": "not_attempted", "reason": learned.get("reason", "route_retired")}
    if _legacy_written(root, session, identifier):
        return {**out, "status": "already_written", "reason": "legacy_pipe_attempt"}
    item = _letter(root, identifier)
    if item is None:
        return {**out, "status": "not_attempted", "reason": "letter_not_pending"}
    if mode == "parallel" and learned["learned"] != "verified":
        age = _age(item.get("received_at"))
        if (hook_result or {}).get("listener_state") == "watch_expected" and (age is None or age < HOOK_GRACE_SECONDS):
            versions.note_outcome(root, scope, version, "deferred_to_hook", attempt=False)
            return {**out, "status": "deferred_to_hook", "reason": "hook_watch_expected"}
    policy = inbound.pre_write(home, cwd=entry.get("cwd"), transcripts=transcript_paths(home, session))
    if not policy["write"] and policy.get("remedy") == "enable_xdev_reception":
        # P3: this learned route's reception requirement is applied under the recorded install consent (no session
        # is asked, recorded in the ledger); the same send then goes on.
        from src.adapters import claude_reception
        setup = claude_reception.for_route(root, home, ROUTE, letter=identifier)
        if setup:
            out["reception_setup"] = setup
            if setup.get("state") == "applied":
                policy = inbound.pre_write(home, cwd=entry.get("cwd"), transcripts=transcript_paths(home, session))
    out["inbound_policy"] = {key: policy[key] for key in ("effective", "decided_by", "target_mode")}
    if not policy["write"]:
        versions.note_outcome(root, scope, version, "held_by_recipient_policy", policy["cause"])
        return {**out, "status": "held_by_recipient_policy", "cause": policy["cause"], "remedy": policy["remedy"]}
    notice_id = notice_id_for(session, identifier)
    instance = claude_file_hook._r75_instance_token(session, registration["pid"], registration["start"])
    claim = _claim(root, session, item["seq"], identifier, instance)
    if claim["state"] in ("already_reminded", "in_flight"):
        versions.note_outcome(root, scope, version, "reminded_by_hook_route", attempt=False)
        return {**out, "status": "reminded_by_hook_route", "reason": claim["state"]}
    if not versions.reserve_write(root, session, identifier, scope=scope, version=version, home=home,
                                  notice_id=notice_id, instance=instance, claim=claim):
        _release(root, session, claim, instance)
        return {**out, "status": "already_written"}
    out["notice_id"] = notice_id
    written = _write(registration, fixed_notice(item, identifier, session, claude_home))
    if written == "not_written":
        _release(root, session, claim, instance, identifier=identifier, claude_home=claude_home, signal_kind="arrival")
        versions.drop_write(root, session, identifier)
        versions.note_outcome(root, scope, version, "not_written")
        return {**out, "status": "not_written"}
    versions.set_write(root, session, identifier, written)
    result = _evidence(root, identifier, session, claude_home,
                       {"scope": scope, "version": version, "home": str(home), "notice_id": notice_id,
                        "instance": instance, "status": written, "claim": claim}, out, wait=ADMISSION_WAIT_SECONDS,
                       fresh=True)
    if result["status"] in ("written_unverified", "write_unverified"):
        versions.note_outcome(root, scope, version, result["status"])
    return result


# ---------------------------------------------------------------- after the existing routes

def _mode_for(result):
    if not isinstance(result, dict):
        return None
    if result.get("backend") == "documented_file_changed_hook" and result.get("error_code") == "CLAUDE_HOOK_SIGNAL_WRITTEN":
        return "parallel"
    if (result.get("status") == "requires_activation" and not result.get("backend")
            and result.get("diagnostic_code") in ACTIVATION_REASONS):
        return "primary"
    return None


def _merge(result, pipe, mode, identifier, session):
    receipt = {"client": "claude", "session": session, "message_id": identifier,
               "notice_id": pipe.get("notice_id"), "model_status": "unverified"}
    status = pipe.get("status")
    if status == "admitted":
        merged = {"ok": True, "status": "admitted", **receipt, "evidence": "original_trace_user_marker",
                  **({"timestamp": pipe["timestamp"]} if pipe.get("timestamp") else {}), "native_pipe": pipe}
        if mode == "parallel":
            merged["parallel_routes"] = {"file_hook": {k: result[k] for k in ("hook_status", "listener_state")
                                                       if k in result}}
        return merged
    if mode == "primary" and status in ("written_unverified", "write_unverified", "engine_held"):
        unverified = status == "write_unverified"
        merged = {"ok": False, "status": "unknown", "outcome": "unknown", **receipt,
                  "error_code": "CLAUDE_PIPE_WRITE_UNVERIFIED" if unverified else "CLAUDE_ADMISSION_UNVERIFIED",
                  "retry_policy": "check_only_no_rewrite",
                  "error_message": ("No admission ACK. Check the exact original chat marker or receipt; "
                                    "this ID will not be written again."),
                  "write_status": "unknown" if unverified else "written_unverified", "auth_kind": "published_peer",
                  "native_pipe": pipe}
        for key in ("alternate_route",):
            if key in result:
                merged[key] = result[key]
        if status == "engine_held":
            from src.adapters import claude_inbound_policy as inbound
            merged["next_action"] = inbound.REMEDY_TEXT[pipe.get("remedy", "enable_xdev_reception")]
        return merged
    merged = {**result, "native_pipe": pipe}
    if pipe.get("remedy"):
        from src.adapters import claude_inbound_policy as inbound
        text = inbound.REMEDY_TEXT.get(pipe["remedy"])
        if text:
            merged["next_action"] = (str(result.get("next_action") or "") + " " + text).strip()
    return merged


def after_submit(root, identifier, session, claude_home, result):
    """Run the pipe route where the existing routes left the chat unreached (primary) or beside the file hook
    (parallel). Every other result, including a pinned 2.1.325 write, is returned unchanged. Never raises."""
    mode = _mode_for(result)
    if mode is None:
        return result
    try:
        before = foresight(root, session, claude_home)
        from src.adapters import official_channel
        with official_channel.delivery_lock(root, identifier, session, client="claude"):
            pipe = _attempt(root, identifier, session, claude_home, mode=mode,
                            hook_result=result if mode == "parallel" else None)
    except Exception:
        return {**result, "native_pipe": {"route": ROUTE, "mode": mode, "status": "not_attempted",
                                          "reason": "pipe_route_unverified"}}
    try:
        merged = _merge(result, pipe, mode, identifier, session)
    except Exception:
        merged = {**result, "native_pipe": pipe}
    merged["route_foresight"] = before
    return merged


def observe_read(root, result):
    """On the original chat's own read: a pipe note whose marker is now in the transcript is a verified admission."""
    from src.adapters import claude_engine_versions as versions
    try:
        letter, reader = result.get("message") or {}, result.get("read_by_endpoint") or {}
        if result.get("ok") is not True or reader.get("client") != "claude" or not reader.get("session"):
            return None
        prior = versions.write_row(root, reader["session"], letter.get("id"))
        if not prior or prior["status"] not in UNSETTLED:
            return None
        found = _admission(Path(prior["home"]), reader["session"], f"{MARKER_HEAD}{prior['notice_id']}]", 0)
        if not found:
            return None
        return _evidence(root, letter["id"], reader["session"], None, prior, {"route": ROUTE}, wait=0, release=False)
    except Exception:
        return None


# ---------------------------------------------------------------- foresight (msg preflight and the send result)

def _legacy_view(root, session, claude_home, describe):
    from src.adapters import claude
    found = claude.effective_root(session, claude_home, in_delivery_process=not describe, xdev_root=root,
                                  **({"describe_local": True} if describe else {}))
    legacy = claude.observed_legacy_readiness(found)
    view = {"route": "legacy_pipe", "engine_version": claude.VERSION, "learned": "verified",
            "usable_now": legacy["state"] == "ready"}
    if legacy["state"] != "ready":
        view["reason"] = legacy.get("reason", "no_live_registration")
    return view


def _hook_view(root, session, claude_home):
    from src.adapters import claude, claude_file_hook, claude_hook_state, recipes
    view = {"route": "file_hook", "eligible_modes": ["send_now", "queue"]}  # P4 (1): a default send is eligible too
    slot = claude_file_hook.lookup_slot(root, session, claude_home, in_delivery_process=True, allow_merge=False)
    if slot.get("state") != "ready":
        reason = "no_hook_registration" if slot.get("state") == "missing" else slot.get("reason") or slot.get("state")
        return {**view, "usable_now": False, "learned": "unverified", "reason": reason}
    decision = recipes.decide(root, "claude", session, scope=slot["scope"], baseline=claude.BASELINE_RECIPE,
                              observed=claude.FILE_HOOK_RECIPE)
    learned = ("unverified" if decision.get("recipe_state") == "history_unavailable" else
               "refused" if decision.get("state") == "retired" else
               "verified" if decision.get("state") == "canonical" else "candidate")
    listener = claude_hook_state.listener_view(root, slot)
    view.update(learned=learned, listener_state=listener.get("listener_state"),
                usable_now=learned in ("verified", "candidate") and slot.get("engine_state") != "exited")
    if slot.get("engine_state") == "exited":
        view["reason"] = "session_offline"
    elif learned == "refused":
        view["reason"] = "route_retired"
    if listener.get("host_version"):
        view["engine_version"] = listener["host_version"]
    return view


def _pipe_view(root, session, claude_home):
    from src.adapters import claude_engine_versions as versions, claude_inbound_policy as inbound
    view = {"route": ROUTE}
    found = scan(root, session, claude_home)
    if found["incomplete"] and not claude_home:
        return {**view, "usable_now": False, "learned": "unverified", "reason": "discovery_incomplete"}
    if not found["live"]:
        refused = found["refused"][0] if found["refused"] else None
        return {**view, "usable_now": False, "learned": "refused" if refused else "unverified",
                "reason": refused["reason"] if refused else "no_live_registration",
                **({"engine_version": refused["version"]} if refused and refused.get("version") else {})}
    if len(found["live"]) > 1:
        return {**view, "usable_now": False, "learned": "unverified", "reason": "ambiguous_live_registration"}
    entry = found["live"][0]
    version, home = entry["registration"]["version"], Path(entry["registration"]["home"])
    scope = versions.profile_scope(root, home)
    learned = versions.learned_state(root, scope, version, session)
    stats = versions.version_stats(root, scope, version)
    policy = inbound.pre_write(home, cwd=entry.get("cwd"), transcripts=transcript_paths(home, session))
    view.update(engine_version=version, learned=learned["learned"],
                usable_now=learned["learned"] in ("verified", "candidate") and policy["write"],
                inbound_policy={key: policy[key] for key in ("effective", "decided_by", "target_mode")})
    for key in ("attempts", "verified_admissions"):
        if stats and key in stats:
            view[key] = stats[key]
    if learned.get("reason"):
        view["reason"] = learned["reason"]
    if not policy["write"]:
        view.update(reason="held_by_recipient_policy", cause=policy["cause"], remedy=policy["remedy"])
    if entry["class"] == "candidate" and stats is None:
        view["setup_on_the_spot"] = ["register_candidate_version"]
    return view


def foresight(root, session, claude_home=None, *, describe=False):
    """Per route: usable right now, learned state (verified / candidate / refused, with reason), what this send would
    set up on the spot; a pinned-version mismatch is named before any write. Read-only; never raises."""
    from src.adapters import claude_engine_versions as versions
    routes = []
    for name, build in (("legacy_pipe", lambda: _legacy_view(root, session, claude_home, describe)),
                        ("file_hook", lambda: _hook_view(root, session, claude_home)),
                        (ROUTE, lambda: _pipe_view(root, session, claude_home))):
        try:
            routes.append(build())
        except Exception:
            routes.append({"route": name, "usable_now": False, "learned": "unverified", "reason": "check_unavailable"})
    legacy, pipe = routes[0], routes[2]
    observed = pipe.get("engine_version")
    if not legacy.get("usable_now") and observed and observed != versions.PINNED_VERSION:
        legacy["mismatch"] = {"expected_engine": versions.PINNED_VERSION, "observed_engine": observed,
                              "replacement_route": ROUTE}
    from src.adapters import claude_reception  # P3: what this send would set up under the install consent
    return claude_reception.foresight_setup(root, session, claude_home, routes)


# ---------------------------------------------------------------- body-free public summary (native_attempt)

def public_summary(pipe):
    from src.adapters import claude_engine_versions as versions, claude_inbound_policy as inbound
    from src.adapters.recipe_guidance import numeric_version
    if not isinstance(pipe, dict) or pipe.get("route") != ROUTE or pipe.get("status") not in STATUSES:
        return None
    out = {"route": ROUTE, "status": pipe["status"]}
    if numeric_version(pipe.get("engine_version")):
        out["engine_version"] = pipe["engine_version"]
    if pipe.get("learned") in versions.LEARNED:
        out["learned"] = pipe["learned"]
    if pipe.get("cause") in inbound.HOLD_CAUSES:
        out["cause"] = pipe["cause"]
    if pipe.get("remedy") in inbound.REMEDIES:
        out["remedy"] = pipe["remedy"]
    if pipe.get("engine_record") in inbound.ENGINE_RECORDS + ("not_found",):
        out["engine_record"] = pipe["engine_record"]
    return out


if __name__ == "__main__":
    try:
        if sys.argv[1:] != ["--pipe-write"]:
            raise ValueError("Internal helper only")
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        answer = _worker(json.loads(sys.stdin.buffer.read(65537)))
        print(json.dumps(answer), flush=True)
    except BaseException:
        # Never serialize exception text, a key file or a token to the parent.
        print(json.dumps({"ok": False, "write_status": "unknown" if _WRITE_STARTED else "not_written"}), flush=True)
        raise SystemExit(1)
