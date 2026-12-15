"""Host-declared MCP caller identity, isolated per call.

This is routing metadata from the connected local host, not cryptographic
identity or permission to execute anything. Never infer a chat from the shared
MCP process environment or its transport session ID.
"""

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
import re
from uuid import UUID


_CALLER = ContextVar("xdev_mcp_caller", default=None)
_CODEX_META = "x-codex-turn-metadata"
_OPENCODE_META = "ai.opencode/sessionID"


def _empty(status="unknown", source="mcp_meta"):
    return {"status": status, "client": None, "session": None, "source": source}


def _chat_uuid(value):
    if not isinstance(value, str):
        return None
    try:
        canonical = str(UUID(value))
    except ValueError:
        return None
    return canonical if canonical == value.lower() else None


def host_instance_digest(instance):
    """Only a short opaque public resolve identifier can corroborate an originating process."""
    if isinstance(instance, str) and re.fullmatch(r"[\w./:-]{1,128}", instance, re.ASCII):
        return hashlib.sha256(instance.encode("ascii")).hexdigest()
    return None


def _normalize(meta, *, retain_catalog=False):
    """Recognize only proved per-call keys; malformed/conflicting IDs fail closed.

    Codex core supplies threadId and x-codex-turn-metadata.thread_id. Its
    sessionId is a runtime instance ID and is intentionally ignored.
    OpenCode V2 supplies ai.opencode/sessionID. DSH/V1 need a Host wrapper;
    this parser never guesses their current chat.
    """
    if meta is not None and not isinstance(meta, Mapping):
        dump = getattr(meta, "model_dump", None)
        if not callable(dump):
            return _empty()
        try:
            meta = dump(by_alias=True)
        except (TypeError, ValueError):
            return _empty()
    if not isinstance(meta, Mapping):
        return _empty()
    candidates = []
    if "threadId" in meta:
        identifier = _chat_uuid(meta["threadId"])
        if identifier is None:
            return _empty(source="invalid_mcp_meta")
        candidates.append(("codex", identifier))
    if _CODEX_META in meta:
        codex = meta[_CODEX_META]
        if isinstance(codex, str):
            if len(codex) > 16384:
                return _empty(source="invalid_mcp_meta")
            try:
                codex = json.loads(codex)
            except ValueError:
                return _empty(source="invalid_mcp_meta")
        if not isinstance(codex, Mapping):
            return _empty(source="invalid_mcp_meta")
        if "thread_id" in codex:
            identifier = _chat_uuid(codex["thread_id"])
            if identifier is None:
                return _empty(source="invalid_mcp_meta")
            candidates.append(("codex", identifier))
    if _OPENCODE_META in meta:
        identifier = meta[_OPENCODE_META]
        if not isinstance(identifier, str) or not re.fullmatch(r"ses_[A-Za-z0-9_-]{1,100}", identifier):
            return _empty(source="invalid_mcp_meta")
        candidates.append(("opencode", identifier))
    if "xdev/session" in meta:
        # A locally connected host may identify its own third-party conversation.
        # Built-in identities retain their existing native provenance.
        from src.adapters import sessions
        address = meta["xdev/session"]
        if (not isinstance(address, Mapping) or not {"client", "session"} <= set(address)
                or set(address) - {"client", "session", "host_instance", "catalog"}):
            return _empty(source="invalid_mcp_meta")
        try:
            client = sessions.client_name(address["client"])
            session = sessions.canonical_session(client, address["session"])
        except ValueError:
            return _empty(source="invalid_mcp_meta")
        if client in sessions.ADAPTERS and (client, session) not in candidates:
            return _empty(source="invalid_mcp_meta")
        candidates.append((client, session))
    unique = set(candidates)
    if len(unique) > 1:
        return _empty("conflict", "conflicting_mcp_meta")
    if not unique:
        return _empty()
    client, session = unique.pop()
    result = {"status": "ready", "client": client, "session": session,
              "source": "xdev_session_meta" if "xdev/session" in meta and client not in {"codex", "opencode"} else client + "_mcp_meta"}
    if retain_catalog and result["source"] == "xdev_session_meta":
        instance = host_instance_digest(address.get("host_instance"))
        catalog = address.get("catalog")
        if instance and ("catalog" not in address or
                         (isinstance(catalog, str) and re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", catalog))):
            result["_catalog_witness"] = (instance, catalog)
    return result


def normalize(meta):
    return _normalize(meta)


@contextmanager
def bind(meta):
    """Bind one request and restore its caller even when execution raises."""
    token = _CALLER.set(_normalize(meta, retain_catalog=True))
    try:
        yield current()
    finally:
        _CALLER.reset(token)


def current():
    """Return a copy so downstream code cannot mutate another call's identity."""
    value = _CALLER.get()
    return {k: v for k, v in value.items() if k != "_catalog_witness"} if value is not None else _empty(source="unbound")


def catalog_witness():
    """Private, per-call correlation only. Nothing here grants a chat an address or a tool."""
    return (_CALLER.get() or {}).get("_catalog_witness")


def in_cli_chat_environment():
    from src.runtime.cli_result import collecting
    return (not collecting() and _CALLER.get() is None and
            (bool(os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID")) or
             os.environ.get("CLAUDE_CODE_CHILD_SESSION") not in (None, "", "0")))


def cli_address_hint(root=None):
    """Offer local CLI arguments. Shared tool processes and child sessions never inherit a chat."""
    from src.runtime.cli_result import collecting
    if collecting() or _CALLER.get() is not None or os.environ.get("CLAUDE_CODE_CHILD_SESSION") not in (None, "", "0"):
        return None
    codex = os.environ.get("CODEX_THREAD_ID")
    claude = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if codex and claude:
        return {"source": "cli_env", "status": "ambiguous", "verified": False}
    if claude and not os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").strip():
        return None
    session = _chat_uuid(codex or claude)
    if not session:
        return None
    client = "codex" if codex else "claude"
    hint = {"source": "cli_env", "status": "suggested", "verified": False,
            "client": client, "session": session, "from_args": ["--from-client", client, "--from-session", session]}
    if root is not None:
        multi_slot = False
        has_pinned_mail = False
        try:
            if client == "claude":
                from src.adapters import claude_file_hook
                multi_slot = claude_file_hook.non_exited_slot_count(root, session) >= 2
            from src.runtime import messages
            has_pinned_mail = messages.has_profile_scoped_pending_mail(root, client, session)
        except Exception:
            multi_slot, has_pinned_mail = False, False
        if multi_slot or has_pinned_mail:
            env_prof = (os.environ.get("CLAUDE_CONFIG_DIR", "").strip() if client == "claude"
                        else (os.environ.get("XDEV_CODEX_HOME") or os.environ.get("CODEX_HOME") or "").strip())
            profile_hint = {
                "needed": True,
                "reason": "multiple_active_slots" if multi_slot else "profile_scoped_mail_present",
                "note": "Pass --as-profile / --from-profile only to disambiguate multiple slots or access profile-pinned mail.",
            }
            if env_prof:
                profile_hint["as_args"] = ["--as-client", client, "--as-session", session, "--as-profile", env_prof]
                profile_hint["from_args"] = ["--from-client", client, "--from-session", session, "--from-profile", env_prof]
            hint["profile_hint"] = profile_hint
    return hint


@contextmanager
def bind_channel(client, session):
    """Bind the native channel's own validated SessionStart hook to one tool call."""
    if client not in {"claude-channel", "codebuddy-channel"} or not session or _chat_uuid(session) != session:
        raise ValueError("Expected an exact native channel chat")
    token = _CALLER.set({"status": "ready", "source": "official_channel_hook",
                         "client": client, "session": session})
    try:
        yield current()
    finally:
        _CALLER.reset(token)


@contextmanager
def bind_dsh(session):
    """One native DSH ToolRunContext invocation, never a Host-wide session."""
    if not isinstance(session, str) or not session.startswith("session-") or _chat_uuid(session[8:]) != session[8:]:
        raise ValueError("An exact native DSH chat is required")
    token = _CALLER.set({"status": "ready", "source": "dsh_host_tool", "client": "dsh", "session": session})
    try:
        yield current()
    finally:
        _CALLER.reset(token)
