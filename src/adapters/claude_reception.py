"""Claude reception enroller for the generic install-level consent registry (P3; src/runtime/reception_consent.py).

Requirements (both inside the reception scope: fixed notes only, reversible, recorded):
- claude.file_hook: xdev's SessionStart / FileChanged / CwdChanged hook entries (P1) in the profile's settings.json,
  so the addressed chat is shown xdev's fixed new-mail note;
- claude.inbound_accept: crossSessionInbound = "accept" (P2), so the engine admits xdev's fixed note sent from this
  device to a chat that bypasses prompts. The user's own explicit "hold"/"refuse" is kept; an organization (managed)
  setting is reported, never fought.

Homes: %USERPROFILE%\\.claude, %USERPROFILE%\\.rec\\claude\\accounts\\<n>\\config and the homes xdev already knows
(profiles enrolled or disabled before). Only directory names and settings.json are read; never credentials.

Previous state kept for an exact restore: whether settings.json existed and its SHA-256, whether the home was
enrolled already and, if so, xdev's own hook groups as they were (xdev's own entries only, never the user's keys),
the previous crossSessionInbound state (also kept by P2's own record) and whether the wait hook was on.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import time


CLIENT = "claude"
REQ_HOOK = "claude.file_hook"
REQ_INBOUND = "claude.inbound_accept"
MAX_SLOTS = 64
MAX_KNOWN = 64
MAX_SESSION_FILES = 1024
SETTLE_SECONDS = 1.5  # after setting accept inside a send, give the engine's settings watcher a moment
MANAGED_HOOK_KEYS = ("allowManagedHooksOnly", "disableAllHooks")
ROUTES = {"file_hook": (REQ_HOOK,), "native_pipe": (REQ_INBOUND,), "legacy_pipe": ()}


def _hook():
    from src.adapters import claude_file_hook
    return claude_file_hook


def home_key(home):
    return _hook()._norm_profile(str(home))[1]


def _plain_dir(path):
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400 and not stat.S_ISLNK(info.st_mode)


def _known_rows(root):
    try:
        db = _hook()._profile_db(root, write=False)
        if db is None:
            return []
        with closing(db):
            return db.execute("SELECT raw_home, enabled FROM opted_profiles ORDER BY updated_at DESC LIMIT ?",
                              (MAX_KNOWN,)).fetchall()
    except (OSError, ValueError, sqlite3.Error):
        return []


def discover(root):
    """This Windows account's Claude config homes: directory names only (bounded, no links followed)."""
    return discover_bounded(root)[0]


def discover_bounded(root):
    """(homes as in discover, incomplete): incomplete when the account slots exceed the bound (C)."""
    hook = _hook()
    found = {}
    rank = {"new": 0, "disabled": 1, "enrolled": 2}

    def add(path, known):
        if not _plain_dir(path):
            return
        try:
            resolved, norm = hook._norm_profile(str(path))
        except (OSError, ValueError):
            return
        prior = found.get(norm)
        if prior is None or rank[known] > rank[prior["known"]]:
            found[norm] = {"home": str(resolved), "known": known}

    base = Path.home()
    add(base / ".claude", "new")
    from src.adapters import claude_slots  # C: the shared bounded slot helper (numeric and org-* slots)
    slots, incomplete = claude_slots.slot_homes(base)
    for home in slots:
        add(home, "new")
    for raw, enabled in _known_rows(root):
        if isinstance(raw, str) and raw:
            add(Path(raw), "enrolled" if enabled else "disabled")
    return list(found.values()), incomplete


# ---------------------------------------------------------------- read-only state

def _settings(home):
    """(present, data-or-None, raw-bytes-or-None) for <home>/settings.json; never follows a link."""
    from src.adapters import claude_inbound_policy as inbound
    path = Path(home) / "settings.json"
    try:
        inbound._regular(path, inbound.SETTINGS_MAX)
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8-sig") or "{}")
    except FileNotFoundError:
        return False, {}, None
    except (OSError, ValueError, UnicodeError):
        return True, None, None
    return True, data if isinstance(data, dict) else None, raw


def _digest(raw):
    return hashlib.sha256(raw).hexdigest() if raw is not None else None


def _our_groups(data):
    """{event: [xdev's own hook groups in order]} and whether any group mixes a user item with ours."""
    hook = _hook()
    groups, mixed = {}, False
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return groups, mixed
    for event, items in hooks.items():
        if not isinstance(items, list):
            continue
        for group in items:
            if hook._is_our_hook_group(group):
                if not all(hook._is_our_hook_item(item) for item in group["hooks"]):
                    mixed = True
                groups.setdefault(event, []).append(group)
    return groups, mixed


def _enrolled(root, norm):
    try:
        db = _hook()._profile_db(root, write=False)
        if db is None:
            return False
        with closing(db):
            row = db.execute("SELECT enabled FROM opted_profiles WHERE norm_home=?", (norm,)).fetchone()
    except (OSError, ValueError, sqlite3.Error):
        return False
    return bool(row and row[0])


def _managed_hooks_blocked():
    """True when an organization (managed) setting allows only managed hooks or disables hooks. Read-only."""
    from src.adapters import claude_inbound_policy as inbound
    sources = [data for _, data in inbound._registry_settings()]
    for directory in inbound._managed_dirs():
        files = [directory / "managed-settings.json"]
        folder = directory / "managed-settings.d"
        try:
            if folder.is_dir() and not folder.is_symlink():
                files += sorted(folder.glob("*.json"))[:64]
        except OSError:
            pass
        for path in files:
            present, data = inbound._read_object(path)
            if present and isinstance(data, dict):
                sources.append(data)
    return any(data.get(key) is True for data in sources for key in MANAGED_HOOK_KEYS)


def _inbound_status(root, home, norm, data):
    from src.adapters import claude_inbound_policy as inbound
    managed, _ = inbound.managed_value()
    if managed in ("hold", "refuse"):
        return "blocked_by_managed_policy"
    value = data.get(inbound.SETTING) if isinstance(data, dict) else None
    if value == "accept":
        return "met"
    if value is None:
        return "unmet"
    if value in ("hold", "refuse"):
        return "kept_user_setting"
    return "unavailable"


def inspect(root, home, refresh=False):
    """Per requirement: met / unmet / kept_user_setting / blocked_by_managed_policy / unavailable. Read-only.

    refresh=True (install / upgrade) also counts outdated xdev hook entries as unmet; a send never rewrites hook
    entries that are present (another Python path in the sending process must not make two processes flap)."""
    hook = _hook()
    resolved, norm = hook._norm_profile(str(home))
    present, data, _ = _settings(resolved)
    if present and data is None:
        unavailable = {"status": "unavailable", "reason": "settings_unreadable"}
        return {"requirements": {REQ_HOOK: unavailable, REQ_INBOUND: dict(unavailable)}}
    enrolled = _enrolled(root, norm)
    groups, _ = _our_groups(data)
    if _managed_hooks_blocked():
        hook_state = {"status": "blocked_by_managed_policy"}
    elif not enrolled or not groups:
        hook_state = {"status": "unmet"}
    else:
        hook_state = {"status": "met"}
        if refresh:
            from src.adapters import claude_hook_state
            desired = hook.hook_entries(root, resolved,
                                        wait_hook=claude_hook_state.wait_hook_installed(resolved))
            if {event: [group] for event, group in desired.items()} != groups:
                hook_state = {"status": "unmet", "reason": "outdated_entries"}
    return {"requirements": {REQ_HOOK: hook_state,
                             REQ_INBOUND: {"status": _inbound_status(root, resolved, norm, data)}},
            "enrolled": enrolled}


# ---------------------------------------------------------------- enroll and exact restore

def _previous(root, resolved, norm):
    from src.adapters import claude_hook_state, claude_inbound_policy as inbound
    present, data, raw = _settings(resolved)
    groups, mixed = _our_groups(data)
    enrolled = _enrolled(root, norm)
    # Formatting tokens only (indent, separators, line ends, BOM); never a user key or value.
    style = ({k: v for k, v in _hook()._detect_json_style(raw, data).items() if k not in ("had_hooks", "had_events")}
             if raw is not None and isinstance(data, dict) else None)
    return {"settings_existed": bool(present), "sha256": _digest(raw), "enrolled_before": enrolled, "style": style,
            "xdev_groups": groups if enrolled else {}, "mixed_groups": mixed,
            "events_before": sorted((data or {}).get("hooks", {}).keys()) if isinstance((data or {}).get("hooks"),
                                                                                       dict) else [],
            "hooks_key_before": isinstance(data, dict) and "hooks" in data,
            "inbound_before": inbound.user_state(resolved),
            "wait_hook_before": bool(enrolled and claude_hook_state.wait_hook_installed(resolved))}


def enroll(root, home, names):
    """Apply the unmet requirements. Hooks and accept go through configure_profile (P1 + P2); accept alone (hooks
    already in place, or held by an organization) goes through P2's own inbound function. Never raises after a
    change: the ledger must learn about anything written."""
    from src.adapters import claude_inbound_policy as inbound
    hook = _hook()
    resolved, norm = hook._norm_profile(str(home))
    previous = _previous(root, resolved, norm)
    state = inspect(root, resolved, refresh=True)["requirements"]
    statuses = {}
    applied = {}
    try:
        want_hook = REQ_HOOK in names and state[REQ_HOOK]["status"] == "unmet"
        want_inbound = REQ_INBOUND in names and state[REQ_INBOUND]["status"] == "unmet"
        if want_hook:
            # A home enrolled before keeps its wait-hook choice; the user's explicit hold/refuse is kept as is.
            out = hook.configure_profile(root, resolved, enable=True,
                                         wait_hook=previous["wait_hook_before"] if previous["enrolled_before"] else None,
                                         set_inbound=state[REQ_INBOUND]["status"] == "unmet")
            applied["hooks"] = out.get("hook_events")
            policy = out.get("inbound_policy") or {}
            applied["inbound"] = policy.get("status")
            statuses[REQ_HOOK] = "met"
            if state[REQ_INBOUND]["status"] == "unmet":
                statuses[REQ_INBOUND] = ("blocked_by_managed_policy" if policy.get("status") == "held_by_managed_setting"
                                         else "met" if policy.get("status") == "accepted" else "unavailable")
        elif want_inbound:
            policy = inbound.enroll(root, resolved, norm)
            applied["inbound"] = policy.get("status")
            statuses[REQ_INBOUND] = ("blocked_by_managed_policy" if policy.get("status") == "held_by_managed_setting"
                                     else "met" if policy.get("status") == "accepted" else "unavailable")
    except Exception as exc:
        applied["error"] = type(exc).__name__
    present_after, _, raw_after = _settings(resolved)
    applied["sha256_after"] = _digest(raw_after)
    # review.11 (B2): what this enrollment itself wrote, field by field; undo reverts only "written"/"created".
    inbound_state = state[REQ_INBOUND]["status"]
    applied["fields"] = {
        inbound.SETTING: ("written" if applied.get("inbound") == "accepted" and previous["inbound_before"] != "accept"
                          else "kept_user_setting" if inbound_state == "kept_user_setting"
                          else "already_met" if inbound_state == "met" else "not_written"),
        "hooks": "written" if applied.get("hooks") else "not_written",
        "settings.json": "created" if present_after and not previous["settings_existed"] else "not_created"}
    changed = (applied["sha256_after"] != previous["sha256"] or _enrolled(root, norm) != previous["enrolled_before"])
    return {"changed": changed, "previous": previous, "applied": applied, "requirements": statuses}


def _rewrite_groups(resolved, previous):
    """Put xdev's own hook groups back exactly as recorded, keeping every user entry and the file's style."""
    hook = _hook()
    path = Path(resolved) / "settings.json"
    present, data, raw = _settings(resolved)
    if not present or data is None:
        return False
    hooks = dict(data.get("hooks") or {})
    recorded = previous.get("xdev_groups") or {}
    before = set(previous.get("events_before") or [])
    for event in list(hooks.keys()) + [e for e in recorded if e not in hooks]:
        current = hooks.get(event, [])
        if not isinstance(current, list):
            continue
        kept, _ = hook._strip_our_items_from_groups(current)
        kept.extend(recorded.get(event, []))
        if kept or event in before:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    updated = dict(data)
    if hooks or previous.get("hooks_key_before"):
        updated["hooks"] = hooks
    else:
        updated.pop("hooks", None)
    style = previous.get("style") if isinstance(previous.get("style"), dict) else hook._detect_json_style(raw, data)
    if updated == data and style == {k: v for k, v in hook._detect_json_style(raw, data).items()
                                     if k in style}:
        return False
    hook._atomic_write_json_styled(path, updated, style)
    return True


def inbound_written(entries):
    """review.11 (B2): did any open ledger entry of this home write crossSessionInbound? True / False / None (unknown).

    A review.11 entry says so in applied.fields; a review.10 entry (no fields) wrote it exactly when its applied
    inbound status is "accepted" (P2 set accept on an unset value). An entry whose applied record is missing or
    unreadable proves nothing: None, and the value is then left as it is (reported as kept_unverified)."""
    from src.adapters import claude_inbound_policy as inbound
    if entries is None:
        return None
    unknown = False
    for entry in entries:
        applied = entry.get("applied") if isinstance(entry, dict) else None
        if not isinstance(applied, dict):
            unknown = True
            continue
        fields = applied.get("fields")
        if isinstance(fields, dict) and inbound.SETTING in fields:
            if fields[inbound.SETTING] == "written":
                return True
        elif applied.get("inbound") == "accepted":
            return True
    return None if unknown else False


def restore(root, home, previous, entries=None):
    """Exact previous state, field by field (review.11 B2): a home xdev enrolled is un-enrolled (P1 removes xdev's
    own hook entries); crossSessionInbound goes back only when this install's ledger entries (entries) wrote it and it
    still holds xdev's value (accept). A value the user set since, or one xdev only kept, stays. Changes the user made
    since are kept and reported (restored instead of restored_exact)."""
    from src.adapters import claude_inbound_policy as inbound
    hook = _hook()
    try:
        resolved, norm = hook._norm_profile(str(home))
    except (OSError, ValueError):
        return {"status": "restore_failed", "reason": "home_unverified"}
    detail = {}
    before = previous.get("inbound_before")
    wrote = inbound_written(entries)
    try:
        if not previous.get("enrolled_before") and _enrolled(root, norm):
            out = hook.configure_profile(root, resolved, enable=False, set_inbound=wrote is True)
            if wrote is True:
                detail["inbound"] = (out.get("inbound_policy") or {}).get("status")
        elif wrote is True and inbound.user_state(resolved) != before:
            detail["inbound"] = inbound.restore(root, resolved, norm).get("status")
        if previous.get("enrolled_before"):
            detail["hooks_rewritten"] = _rewrite_groups(resolved, previous)
        # A copied profile may carry an inherited record (P2); the ledger's own baseline decides here. Only xdev's
        # own value (accept), written by this install, is put back; a value the user set since is left alone.
        if (wrote is True and before in inbound.STATES and before != "accept"
                and inbound.user_state(resolved) == "accept"):
            inbound._write_value(Path(resolved) / "settings.json", None if before == "absent" else before)
            detail["inbound"] = "restored"
        elif wrote is not True and inbound.user_state(resolved) != before:
            detail["inbound"] = "kept_user_setting" if wrote is False else "kept_unverified"
        # A settings.json that only xdev created and that is empty again goes away, as it was.
        present, data, _ = _settings(resolved)
        if not previous.get("settings_existed") and present and data == {}:
            (Path(resolved) / "settings.json").unlink()
            detail["created_file_removed"] = True
    except Exception as exc:
        return {"status": "restore_failed", "error": type(exc).__name__}
    present, _, raw = _settings(resolved)
    exact = (bool(present) == bool(previous.get("settings_existed")) and _digest(raw) == previous.get("sha256"))
    if exact:
        status = "restored_exact"
    elif detail.get("inbound") == "user_changed_since":
        status = "user_changed_since"
    else:
        status = "restored"
    return {"status": status, **detail}


# ---------------------------------------------------------------- sends and learned routes

def _session_homes(root, session, candidates):
    """Homes among candidates holding this chat's registration (sessions/<pid>.json) or transcript. Bounded."""
    from src.adapters import claude_pipe_route
    hits = []
    for item in candidates:
        home = Path(item["home"])
        hit = bool(claude_pipe_route.transcript_paths(home, session))
        directory = home / "sessions"
        if not hit and _plain_dir(directory):
            try:
                with os.scandir(directory) as entries:
                    for count, entry in enumerate(entries):
                        if count >= MAX_SESSION_FILES:
                            break
                        if not entry.name.endswith(".json") or not entry.is_file(follow_symlinks=False):
                            continue
                        try:
                            if entry.stat(follow_symlinks=False).st_size > 32768:
                                continue
                            row = json.loads(Path(entry.path).read_text(encoding="utf-8-sig"))
                        except (OSError, ValueError):
                            continue
                        if isinstance(row, dict) and row.get("sessionId") == session:
                            hit = True
                            break
            except OSError:
                pass
        if hit:
            hits.append(item)
    return hits


def target_home(root, session, claude_home=None):
    """(home, known) for this chat: the file hook's registered home, else the single home of this account (see
    discover) holding the chat or named by the address's claude_home. Only this account's Claude homes are ever
    set up on the fly; None when the home cannot be told apart."""
    hook = _hook()
    if not claude_home:
        try:
            slot = hook.lookup_slot(root, session, None, in_delivery_process=True, allow_merge=False)
        except Exception:
            slot = {}
        if slot.get("state") == "ready" and slot.get("raw_home") and not slot.get("dir_missing"):
            return slot["raw_home"], "enrolled"
    homes = discover(root)
    if claude_home:
        try:
            wanted = hook._norm_profile(str(claude_home))[1]
        except (OSError, ValueError):
            return None
        match = [item for item in homes if hook._norm_profile(item["home"])[1] == wanted]
        return (match[0]["home"], match[0]["known"]) if match else None
    hits = _session_homes(root, session, homes)
    if len(hits) == 1:
        return hits[0]["home"], hits[0]["known"]
    return None


def before_send(root, identifier, session, claude_home=None):
    """A send to a chat whose profile is not set up for reception: set it up now under the recorded install consent
    (no session is asked). None when there is no consent, nothing to do, or the home cannot be told apart."""
    from src.runtime import reception_consent
    try:
        if not reception_consent.granted(root):
            return None
        found = target_home(root, session, claude_home)
        if not found:
            return None
        home, known = found
        state = inspect(root, home)["requirements"]
        if all(v["status"] != "unmet" for v in state.values()):
            return None
        setup = reception_consent.ensure(root, CLIENT, home, trigger="send", letter=identifier, known=known)
        return setup if setup.get("state") not in ("already_met", "not_consented") else None
    except Exception:
        return {"state": "error", "reason": "reception_setup_unverified", "client": CLIENT}


def for_route(root, home, route, *, letter=None):
    """A route the learning layer uses (e.g. a learned engine version's pipe) needs a reception requirement that is
    not met: apply it under the recorded consent. None when there is no consent."""
    from src.runtime import reception_consent
    try:
        if not reception_consent.granted(root):
            return None
        known = next((item["known"] for item in discover(root) if home_key(item["home"]) == home_key(home)), None)
        setup = reception_consent.ensure(root, CLIENT, home, route=route, trigger="learned_route",
                                         letter=letter if isinstance(letter, str) and letter else None, known=known)
        if setup.get("state") == "applied":
            time.sleep(SETTLE_SECONDS)
        return setup
    except Exception:
        return {"state": "error", "reason": "reception_setup_unverified", "client": CLIENT}


NOTE = {
    "applied_now": ("xdev set up reception for this chat's Claude profile under the installation's recorded consent "
                    "(hooks and accept for fixed notes; recorded in the reception ledger: xdev ai --reception-status). "
                    "The note reached the chat in this send."),
    "applied_next_start": ("xdev set up reception for this chat's Claude profile under the installation's recorded "
                           "consent (hooks and accept for fixed notes; recorded in the reception ledger: xdev ai "
                           "--reception-status). A chat that is already running picks it up at its next start or "
                           "resume; until then this letter waits in the inbox, and xdev's startup check offers the "
                           "waiting letters again once that chat has started with the hooks."),
    "opted_out": ("The user turned xdev reception off for this chat's Claude profile; xdev keeps it off. The letter "
                  "waits in the inbox."),
    "blocked_by_managed_policy": ("An organization (managed) setting decides reception for this profile; xdev does "
                                  "not override it. The letter waits in the inbox."),
    "refused_out_of_scope": ("A requirement outside the reception scope was refused; nothing was changed."),
    "kept_user_setting": ("This Claude profile's own crossSessionInbound value (hold or refuse) was set by the user; "
                          "xdev keeps it. The file hook route (--queue) and the next start still remind the chat."),
    "applied_for_route": ("xdev set this chat's Claude profile to accept fixed notes (crossSessionInbound) under the "
                          "installation's recorded consent, for the learned pipe route, and went on with this send; "
                          "native_pipe shows whether the running engine admitted the note. Recorded in the reception "
                          "ledger: xdev ai --reception-status."),
}
NOTE_ZH = {
    "applied_now": "xdev 已凭安装时记录的授权为该聊天的 Claude 配置接好收信（钩子与固定便条放行，已记账），本次已把便条送进聊天。",
    "applied_next_start": ("xdev 已凭安装时记录的授权为该聊天的 Claude 配置接好收信（钩子与固定便条放行，已记账）。"
                           "已在运行的聊天要到下次启动或续接时才挂上；在那之前信在信箱里等待，该聊天带着钩子启动后由 xdev 的启动检查再次提醒。"),
    "opted_out": "用户已为该 Claude 配置关闭 xdev 收信，xdev 保持关闭；信在信箱里等待。",
    "blocked_by_managed_policy": "该配置的收信由组织策略决定，xdev 不覆盖；信在信箱里等待。",
    "refused_out_of_scope": "有一项超出收信范围的要求已被拒绝，没有做任何改动。",
    "kept_user_setting": "该 Claude 配置里的 crossSessionInbound（hold 或 refuse）是用户自己设的，xdev 保留不动；钩子路线（--queue）和下次启动仍会提醒。",
    "applied_for_route": ("xdev 已凭安装时记录的授权，为学到的管道路线把该聊天的 Claude 配置设为接纳固定便条（crossSessionInbound），"
                          "并在本次投递里继续送出；运行中的引擎是否已接纳，以 native_pipe 的结果为准。已记账。"),
}


def annotate(result, setup):
    """Say honestly in the send result what was set up and when a running chat sees it."""
    if not isinstance(result, dict):
        return result
    if not setup:
        setup = (result.get("native_pipe") or {}).get("reception_setup") if isinstance(result.get("native_pipe"),
                                                                                       dict) else None
        if not setup:
            return result
    state = setup.get("state")
    view = {k: v for k, v in setup.items() if k != "home"}
    delivered = result.get("status") == "admitted" or (result.get("native_pipe") or {}).get("status") == "admitted"
    if state == "applied" and setup.get("route") == "native_pipe" and not delivered:
        key = "applied_for_route"
    elif state == "applied":
        key = "applied_now" if delivered else "applied_next_start"
    else:
        key = state if state in NOTE else None
    if key:
        view["note"], view["note_zh"] = NOTE[key], NOTE_ZH[key]
    return {**result, "reception_setup": view}


def foresight_setup(root, session, claude_home, routes):
    """msg preflight: name what this send would set up on the spot under the recorded consent. Read-only."""
    try:
        from src.runtime import reception_consent
        if not reception_consent.granted(root):
            return routes
        found = target_home(root, session, claude_home)
        if not found:
            return routes
        state = inspect(root, found[0])["requirements"]
        for view in routes:
            if view.get("route") == "file_hook" and state[REQ_HOOK]["status"] == "unmet" and not view.get("usable_now"):
                view.setdefault("setup_on_the_spot", []).append("enroll_profile_under_install_consent")
            if (view.get("route") == "native_pipe" and state[REQ_INBOUND]["status"] == "unmet"
                    and view.get("remedy") == "enable_xdev_reception"):
                view.setdefault("setup_on_the_spot", []).append("inbound_accept_under_install_consent")
    except Exception:
        pass
    return routes


def _register():
    from src.runtime import reception_consent as rc
    rc.register(rc.Enroller(
        client=CLIENT, label="Claude",
        requirements=(
            rc.Requirement(REQ_HOOK, effect="deliver_fixed_notice", injects="fixed_notice", reversible=True,
                           summary={"zh": "xdev 的启动、文件变化、切换目录钩子，让聊天收到固定格式新信便条",
                                    "en": "xdev's start, file-change and directory-change hooks that show the chat a "
                                          "fixed new-mail note"}),
            rc.Requirement(REQ_INBOUND, effect="admit_fixed_notice", injects="fixed_notice", reversible=True,
                           summary={"zh": "crossSessionInbound=accept，让引擎接纳本机 xdev 递来的固定便条",
                                    "en": "crossSessionInbound=accept so the engine admits xdev's fixed note from "
                                          "this device"}),
        ),
        routes=dict(ROUTES), discover=discover, inspect=inspect, enroll=enroll, restore=restore,
        home_key=home_key, effect="running_chat_next_start"))


_register()
