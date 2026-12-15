"""Install-level reception consent, the enroller registry and the enrollment ledger (P3; user 23b #205-#208, D129-D131).

xdev is a base tool: AI chats start it on their own to reach other AIs. The user authorizes the installation once,
and that authorization covers the local setup an AI client needs to *receive* xdev notes ("reception scope"):

- notes only: what reaches a chat is xdev's fixed-format new-mail note (sender, subject, letter ID, how to read it);
  a letter body is never injected, it is read with msg read as data, and anything a letter asks for is judged by
  the recipient under its own rules;
- reversible: every change is recorded here with its exact previous state and can be restored;
- recorded: every change and every refusal is in the ledger and reported in plain words.

There is no per-session or per-chat approval. Later targets (a client home a send meets for the first time) and
routes the learning layer adopts later inherit the same consent, inside the reception scope only. Anything outside
it (credentials, permission escalation, acting for the recipient, irreversible changes, injecting more than the
fixed note) is refused with a clear message and never applied.

Nothing in this module is specific to one client. An enroller (one per client; Claude is the first, see
src/adapters/claude_reception.py) plugs in with:

  client         stable client name ("claude"; later "dsh", "codex", "antigravity", "workbuddy", ...)
  label          human name for notices
  requirements   tuple of Requirement(name, effect, injects, reversible, summary): what the client needs to receive
                 a note. Only effects in RECEPTION_EFFECTS, reversible, injecting at most the fixed note, are inside
                 the consent; everything else is refused (OUT_OF_SCOPE names the usual cases).
  routes         {route name: (requirement names)} so a learned route can say what it needs
  discover(root) -> [{"home": str, "known": "new" | "enrolled" | "disabled"}]  (directory names and the client's
                 own settings file only; never credentials)
  inspect(root, home, refresh) -> {"requirements": {name: {"status": STATUS, ...}}}  read-only. STATUS is met,
                 unmet, kept_user_setting (the user's own explicit value is kept), blocked_by_managed_policy
                 (an organization setting decides; never fought) or unavailable.
  enroll(root, home, names) -> {"changed": bool, "previous": {...}, "applied": {...}, "requirements": {...}}
                 "previous" must be enough for restore() to put the home back exactly as it was.
  restore(root, home, previous[, entries]) -> {"status": "restored_exact" | "restored" | "user_changed_since" | ...}
                 entries (optional keyword): [{"requirements": [...], "applied": {...} or None}] of the home's open
                 ledger rows, so a
                 restore reverts only what those entries wrote (applied.fields: written / kept_user_setting /
                 created ...) and keeps every value the user set since (review.11 B2).
  home_key(home) -> stable key for one home (for Claude the normalized config path)
  effect         short code saying when a running chat sees the change (e.g. "running_chat_next_start")

Files: <root>/state/reception/consent.json (the consent record) and ledger.sqlite3 (changes, refusals and the
user's own per-home choices). xdev 1.1.4 and earlier never read them.
"""
import argparse
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import importlib
import inspect
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import time


SCHEMA = "xdev.reception.v1"
CONSENT_VERSION = 1
SCOPE = "reception"
STATES = ("granted", "declined")
TRIGGERS = ("install", "upgrade", "rollback", "send", "learned_route", "cli")
REQUIREMENT_STATUSES = ("met", "unmet", "kept_user_setting", "blocked_by_managed_policy", "unavailable")
HOME_STATUSES = ("enrolled", "updated", "unchanged", "skipped", "blocked", "refused", "error")
RECEPTION_EFFECTS = {
    "deliver_fixed_notice": "show xdev's fixed-format new-mail note to the addressed chat",
    "admit_fixed_notice": "let the client accept xdev's fixed-format note sent from this device",
}
OUT_OF_SCOPE = {
    "credential": ("凭据、密钥或令牌的读取、保存或修改", "reading, storing or changing a credential, key or token"),
    "permission_escalation": ("提高聊天或工具的权限", "raising a chat's or a tool's permissions"),
    "act_for_recipient": ("替收信方执行动作", "executing actions on the recipient's behalf"),
    "irreversible": ("无法精确恢复的改动", "a change that cannot be restored exactly"),
    "injects_content": ("向聊天注入固定便条以外的内容", "injecting anything beyond the fixed new-mail note"),
    "unknown_effect": ("未声明为收信用途的改动", "a change not declared as reception setup"),
}
BUILTIN_ENROLLERS = ("src.adapters.claude_reception",)
LEDGER_TIMEOUT = 10.0
MAX_HISTORY = 20
UNDO_HINT = {
    "zh": ("撤销办法：重新运行安装或升级并加 --no-reception-setup（停止配置并按台账恢复原状）；只撤销某一个 Claude 配置目录："
           "xdev ai --disable-claude-hook --claude-home <目录>；用新版安装包 install.py rollback 回退时也会按台账恢复。"
           "随时查看记录：xdev ai --reception-status；全部撤销：xdev ai --reception-undo。"),
    "en": ("To undo: run install or upgrade again with --no-reception-setup (stops the setup and restores the recorded "
           "previous state); for one Claude config folder only: xdev ai --disable-claude-hook --claude-home <folder>; "
           "install.py rollback from the newer kit also restores the ledger. See the record any time with "
           "xdev ai --reception-status; undo everything with xdev ai --reception-undo."),
}


@dataclass(frozen=True)
class Requirement:
    name: str
    effect: str
    injects: str = "fixed_notice"
    reversible: bool = True
    summary: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Enroller:
    client: str
    label: str
    requirements: tuple
    routes: dict
    discover: object
    inspect: object
    enroll: object
    restore: object
    home_key: object
    effect: str = "running_chat_next_start"

    def requirement(self, name):
        return next((r for r in self.requirements if r.name == name), None)


_REGISTRY = {}
_LOADED = False


# ---------------------------------------------------------------- registry

def register(enroller):
    """Add or replace one client's enroller (the generic interface above)."""
    if not isinstance(enroller, Enroller) or not enroller.client:
        raise ValueError("Expected an Enroller")
    _REGISTRY[enroller.client] = enroller
    return enroller


def unregister(client):
    _REGISTRY.pop(client, None)


def enrollers():
    global _LOADED
    if not _LOADED:
        _LOADED = True
        for name in BUILTIN_ENROLLERS:
            try:
                importlib.import_module(name)
            except Exception:
                continue
    return [_REGISTRY[name] for name in sorted(_REGISTRY)]


def enroller_for(client):
    enrollers()
    return _REGISTRY.get(client)


def scope_check(requirement):
    """None when the requirement is inside the reception consent, else the refusal code (an OUT_OF_SCOPE key)."""
    if requirement is None:
        return "unknown_effect"
    if requirement.effect in OUT_OF_SCOPE:
        return requirement.effect
    if requirement.effect not in RECEPTION_EFFECTS:
        return "unknown_effect"
    if requirement.injects not in ("fixed_notice", "none"):
        return "injects_content"
    if requirement.reversible is not True:
        return "irreversible"
    return None


def refusal_text(code, requirement_name):
    zh, en = OUT_OF_SCOPE.get(code, OUT_OF_SCOPE["unknown_effect"])
    return {"zh": (f"xdev 不会凭安装时的收信授权去做这件事（{requirement_name}）：{zh}。这超出了收信范围"
                   "（只递固定格式便条、可恢复、有记录），已拒绝且没有做任何改动；需要的话请用户自己决定并操作。"),
            "en": (f"xdev will not do this under the installation's reception consent ({requirement_name}): {en}. "
                   "It is outside the reception scope (fixed notes only, reversible, recorded); it was refused and "
                   "nothing was changed. The user can decide and do it themselves.")}


# ---------------------------------------------------------------- files

def _now_iso(epoch=None):
    stamp = datetime.fromtimestamp(epoch if epoch is not None else time.time(), timezone.utc)
    return stamp.isoformat(timespec="seconds").replace("+00:00", "Z")


def _dir(root):
    return Path(root) / "state" / "reception"


def _ordinary(path):
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError("The reception record requires ordinary private files")
    return info


def consent(root):
    """The recorded consent, or None. A damaged record reads as None (nothing is set up from it)."""
    path = _dir(root) / "consent.json"
    try:
        info = _ordinary(path)
        if info.st_size > 262144:
            return None
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(data, dict) or data.get("scope") != SCOPE or data.get("state") not in STATES:
        return None
    return data


def granted(root):
    record = consent(root)
    return bool(record and record["state"] == "granted")


def _write_consent(root, state, by, product_version):
    directory = _dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    previous = consent(root) or {}
    history = list(previous.get("history") or [])[-(MAX_HISTORY - 1):]
    entry = {"state": state, "at": _now_iso(), "by": by, "product_version": product_version}
    history.append(entry)
    record = {
        "schema": 1, "scope": SCOPE, "consent_version": CONSENT_VERSION, "state": state,
        "recorded_at": previous.get("recorded_at") if previous.get("state") == state else entry["at"],
        "confirmed_at": entry["at"], "by": by, "product_version": product_version,
        "covers": {"zh": "允许 xdev 为本机 AI 应用做收信所需的配置：只递固定格式便条、可恢复、有记录；"
                         "以后的新目标和学到的路线在同一范围内继承本同意。",
                   "en": "lets xdev configure local AI clients to receive xdev notes: fixed notes only, reversible, "
                         "recorded; later targets and learned routes inherit this consent within the same scope."},
        "history": history,
    }
    raw = (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    target = directory / "consent.json"
    if target.exists():
        _ordinary(target)
    fd, temp = tempfile.mkstemp(dir=str(directory), prefix=".consent-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        os.replace(temp, target)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
    return record


def _ledger(root, *, write=True):
    directory = _dir(root)
    path = directory / "ledger.sqlite3"
    for candidate in (path, *(path.with_name(path.name + s) for s in ("-journal", "-wal", "-shm"))):
        try:
            _ordinary(candidate)
        except FileNotFoundError:
            continue
    if not write and not path.is_file():
        return None
    if write:
        directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path.resolve().as_uri() + ("?mode=rwc" if write else "?mode=ro"), uri=True,
                         timeout=LEDGER_TIMEOUT)
    db.row_factory = sqlite3.Row
    if write:
        try:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS reception_ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                           "at REAL NOT NULL, client TEXT NOT NULL, home_key TEXT NOT NULL, home TEXT NOT NULL, "
                           "action TEXT NOT NULL, requirements TEXT NOT NULL, previous TEXT, applied TEXT, "
                           "trigger TEXT NOT NULL, consent_version INTEGER, letter TEXT, route TEXT, reason TEXT, "
                           "restored_at REAL, restore_result TEXT)")
                db.execute("CREATE TABLE IF NOT EXISTS reception_user_choices (client TEXT NOT NULL, "
                           "home_key TEXT NOT NULL, home TEXT NOT NULL, choice TEXT NOT NULL, source TEXT NOT NULL, "
                           "at REAL NOT NULL, PRIMARY KEY(client, home_key))")
        except BaseException:
            db.close()
            raise
    return db


def _short(key):
    return hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- applying under consent

def _choice(db, client, key):
    row = db.execute("SELECT choice, source FROM reception_user_choices WHERE client=? AND home_key=?",
                     (client, key)).fetchone()
    return dict(row) if row else None


def _has_history(db, client, key):
    return db.execute("SELECT 1 FROM reception_ledger WHERE client=? AND home_key=? AND action='enroll' LIMIT 1",
                      (client, key)).fetchone() is not None


def _log_refusal(db, enroller_client, key, home, names, code, trigger, letter, route):
    cursor = db.execute(
        "INSERT INTO reception_ledger (at, client, home_key, home, action, requirements, previous, applied, trigger, "
        "consent_version, letter, route, reason) VALUES (?,?,?,?,?,?,NULL,NULL,?,?,?,?,?)",
        (time.time(), enroller_client, key, home, "refused", json.dumps(sorted(names)), trigger, CONSENT_VERSION,
         letter, route, code))
    return cursor.lastrowid


def _apply(root, enroller, home, *, names, trigger, refresh, known=None, letter=None, route=None):
    """Inspect, apply the unmet in-scope requirements and record the change, under one ledger write lock."""
    try:
        key = enroller.home_key(home)
    except (OSError, ValueError):
        return {"home": str(home), "status": "error", "reason": "home_unverified"}
    view = {"home": str(home), "home_key": _short(key)}
    refused = [n for n in names if scope_check(enroller.requirement(n))]
    wanted = [n for n in names if n not in refused]
    try:
        with closing(_ledger(root)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if refused:
                for name in refused:
                    code = scope_check(enroller.requirement(name))
                    view.setdefault("refused", []).append(
                        {"requirement": name, "code": code, "message": refusal_text(code, name),
                         "ledger_id": _log_refusal(db, enroller.client, key, str(home), [name], code, trigger,
                                                   letter, route)})
            choice = _choice(db, enroller.client, key)
            if choice and choice["choice"] == "disabled":
                return {**view, "status": "skipped", "reason": "opted_out_by_user"}
            if known == "disabled" and not _has_history(db, enroller.client, key) and not choice:
                # Turned off before any consent existed: that was the user's choice; keep it.
                db.execute("INSERT OR REPLACE INTO reception_user_choices VALUES (?,?,?,?,?,?)",
                           (enroller.client, key, str(home), "disabled", "disabled_before_consent", time.time()))
                return {**view, "status": "skipped", "reason": "disabled_by_user_earlier"}
            if not wanted:
                return {**view, "status": "refused"}
            state = enroller.inspect(root, home, refresh)
            statuses = {n: (state.get("requirements", {}).get(n) or {}).get("status", "unavailable") for n in wanted}
            unmet = [n for n in wanted if statuses[n] == "unmet"]
            view["requirements"] = statuses
            if not unmet:
                blocked = any(s == "blocked_by_managed_policy" for s in statuses.values())
                met = any(s in ("met", "kept_user_setting") for s in statuses.values())
                status = "blocked" if blocked and not met else "unchanged"
                return {**view, "status": status, **({"blocked": True} if blocked else {})}
            out = enroller.enroll(root, home, unmet)
            results = dict(statuses)
            results.update(out.get("requirements") or {})
            view["requirements"] = results
            if not out.get("changed"):
                blocked = any(s == "blocked_by_managed_policy" for s in results.values())
                return {**view, "status": "blocked" if blocked else "unchanged",
                        **({"blocked": True} if blocked else {})}
            cursor = db.execute(
                "INSERT INTO reception_ledger (at, client, home_key, home, action, requirements, previous, applied, "
                "trigger, consent_version, letter, route) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                # "previous" keeps its key order: a restore writes recorded entries back exactly as they were.
                (time.time(), enroller.client, key, str(home), "enroll", json.dumps(sorted(unmet)),
                 json.dumps(out.get("previous")), json.dumps(out.get("applied"), sort_keys=True),
                 trigger, CONSENT_VERSION, letter, route))
            was = (out.get("previous") or {}).get("enrolled_before")
            blocked = any(s == "blocked_by_managed_policy" for s in results.values())
            return {**view, "status": "updated" if was else "enrolled", "ledger_id": cursor.lastrowid,
                    **({"blocked": True} if blocked else {})}
    except (OSError, ValueError, sqlite3.Error) as exc:
        return {**view, "status": "error", "reason": type(exc).__name__}


def setup(root, *, by, choice=None, product_version=None):
    """Install / upgrade / rollback: record the consent and run every registered enroller.

    choice: "grant" (the user asked for it), "decline" (opt out: record it and undo the ledger), "if_granted" (only
    when a granted record exists; never creates one), or None (keep a recorded opt-out; otherwise grant)."""
    record = consent(root)
    if choice == "decline":
        _write_consent(root, "declined", by, product_version)
        undone = restore_all(root, reason="opt_out")
        summary = {"consent": "declined", "action": "declined", "clients": [], "undone": undone}
        return {**summary, "user_notice": user_notice(summary)}
    if choice == "if_granted" and not (record and record["state"] == "granted"):
        summary = {"consent": record["state"] if record else "absent", "action": "not_run", "clients": []}
        return {**summary, "user_notice": user_notice(summary)}
    if choice is None and record and record["state"] == "declined":
        summary = {"consent": "declined", "action": "kept_opt_out", "clients": []}
        return {**summary, "user_notice": user_notice(summary)}
    if choice != "if_granted":
        record = _write_consent(root, "granted", by, product_version)
    trigger = by if by in TRIGGERS else "install"
    clients = []
    for enroller in enrollers():
        entry = {"client": enroller.client, "label": enroller.label, "homes": []}
        try:
            found = enroller.discover(root)
        except Exception as exc:
            entry["error"] = type(exc).__name__
            clients.append(entry)
            continue
        names = [r.name for r in enroller.requirements]
        for item in found:
            try:
                outcome = _apply(root, enroller, item["home"], names=names, trigger=trigger, refresh=True,
                                 known=item.get("known"))
            except Exception as exc:
                outcome = {"home": str(item.get("home")), "status": "error", "reason": type(exc).__name__}
            entry["homes"].append(outcome)
        clients.append(entry)
    counts = {status: 0 for status in HOME_STATUSES}
    for entry in clients:
        for outcome in entry["homes"]:
            counts[outcome["status"]] = counts.get(outcome["status"], 0) + 1
            if outcome.get("blocked") and outcome["status"] != "blocked":
                counts["blocked"] += 1
    summary = {"consent": "granted", "action": "setup", "consent_recorded_at": record.get("recorded_at"),
               "clients": clients, "counts": counts}
    return {**summary, "user_notice": user_notice(summary)}


def ensure(root, client, home, *, names=None, route=None, trigger="send", letter=None, known=None):
    """A later target or a learned route: apply its unmet reception requirements under the recorded consent, without
    asking any session; record it; out-of-scope requirements are refused with a clear message. Never raises."""
    try:
        record = consent(root)
        if not record:
            return {"state": "not_consented"}
        if record["state"] != "granted":
            return {"state": "declined"}
        enroller = enroller_for(client)
        if enroller is None:
            return {"state": "no_enroller", "client": client}
        if route is not None:
            if route not in enroller.routes:
                return {"state": "route_unknown", "client": client, "route": route}
            names = list(enroller.routes[route])
        names = list(names) if names is not None else [r.name for r in enroller.requirements]
        if not names:
            return {"state": "nothing_required", "client": client}
        outcome = _apply(root, enroller, home, names=names, trigger=trigger if trigger in TRIGGERS else "send",
                         refresh=False, known=known, letter=letter, route=route)
    except Exception as exc:
        return {"state": "error", "reason": type(exc).__name__, "client": client}
    state = {"enrolled": "applied", "updated": "applied", "unchanged": "already_met", "skipped": "opted_out",
             "blocked": "blocked_by_managed_policy", "refused": "refused_out_of_scope",
             "error": "error"}[outcome["status"]]
    if state == "already_met" and "kept_user_setting" in (outcome.get("requirements") or {}).values():
        state = "kept_user_setting"
    result = {"state": state, "client": client, "home_key": outcome.get("home_key"), "trigger": trigger,
              "requirements": outcome.get("requirements", {}), "consent": "install",
              "consent_recorded_at": record.get("recorded_at")}
    for key in ("ledger_id", "reason", "refused"):
        if key in outcome:
            result[key] = outcome[key]
    if route:
        result["route"] = route
    if state == "applied":
        result["effect"] = enroller.effect
    if outcome.get("refused") and state != "applied":
        result["state"] = "refused_out_of_scope"
    return result


def public_summary(setup_view):
    """Codes only, for the stored send summary (native_attempt): no paths, no text."""
    if not isinstance(setup_view, dict) or setup_view.get("state") not in (
            "applied", "already_met", "opted_out", "blocked_by_managed_policy", "refused_out_of_scope", "error",
            "declined", "kept_user_setting"):
        return None
    out = {"state": setup_view["state"]}
    if isinstance(setup_view.get("client"), str) and len(setup_view["client"]) <= 64:
        out["client"] = setup_view["client"]
    reqs = setup_view.get("requirements")
    if isinstance(reqs, dict):
        out["requirements"] = {k: v for k, v in reqs.items()
                               if isinstance(k, str) and len(k) <= 64 and v in REQUIREMENT_STATUSES}
    for key in ("trigger", "effect", "route"):
        if isinstance(setup_view.get(key), str) and len(setup_view[key]) <= 64:
            out[key] = setup_view[key]
    return out


# ---------------------------------------------------------------- the user's own choices, restore

def note_user_choice(root, client, home, choice, *, source="cli"):
    """The user's own --enable/--disable for one home: a disable is a sticky opt-out for that home; either way the
    user's act becomes that home's baseline, so open ledger entries for it are no longer restored."""
    enroller = enroller_for(client)
    if enroller is None or choice not in ("enabled", "disabled"):
        return None
    if consent(root) is None and not (_dir(root) / "ledger.sqlite3").exists():
        return None  # nothing recorded yet: a home disabled now is still seen as the user's choice later
    key = enroller.home_key(home)
    now = time.time()
    with closing(_ledger(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR REPLACE INTO reception_user_choices VALUES (?,?,?,?,?,?)",
                   (client, key, str(home), choice, source, now))
        changed = db.execute("UPDATE reception_ledger SET restored_at=?, restore_result=? WHERE client=? AND "
                             "home_key=? AND action='enroll' AND restored_at IS NULL",
                             (now, "superseded_by_user_" + choice, client, key)).rowcount
    return {"client": client, "choice": choice, "superseded_entries": changed}


def restore_all(root, *, reason):
    """Rollback, uninstall or opt-out: put every home with open ledger entries back to the state recorded before
    the first of them. Each home is restored by its own client's enroller."""
    try:
        probe = _ledger(root, write=False)
    except (OSError, ValueError, sqlite3.Error):
        return {"reason": reason, "homes": [], "error": "ledger_unverified"}
    if probe is None:
        return {"reason": reason, "homes": []}
    with closing(probe):
        try:
            rows = probe.execute("SELECT id, client, home_key, home, previous, requirements, applied FROM "
                                 "reception_ledger WHERE action='enroll' AND restored_at IS NULL ORDER BY id").fetchall()
        except sqlite3.Error:
            return {"reason": reason, "homes": [], "error": "ledger_unverified"}
    groups = {}
    for row in rows:
        groups.setdefault((row["client"], row["home_key"]), []).append(dict(row))
    results = []
    for (client, key), entries in groups.items():
        first = entries[0]
        enroller = enroller_for(client)
        view = {"client": client, "home": first["home"], "home_key": _short(key), "entries": len(entries)}
        if enroller is None:
            results.append({**view, "status": "enroller_unavailable"})
            continue
        try:
            previous = json.loads(first["previous"]) if first["previous"] else {}
            with closing(_ledger(root)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                still = [r["id"] for r in db.execute(
                    "SELECT id FROM reception_ledger WHERE client=? AND home_key=? AND action='enroll' AND "
                    "restored_at IS NULL", (client, key)).fetchall()]
                if not still:
                    results.append({**view, "status": "already_restored"})
                    continue
                out = _restore(enroller, root, first["home"], previous, [_entry(e) for e in entries])
                status = out.get("status", "restore_failed")
                if status != "restore_failed":
                    db.executemany("UPDATE reception_ledger SET restored_at=?, restore_result=? WHERE id=?",
                                   [(time.time(), f"{reason}:{status}", i) for i in still])
        except Exception as exc:
            out, status = {"error": type(exc).__name__}, "restore_failed"
        results.append({**view, "status": status, **{k: v for k, v in out.items() if k not in ("status",)}})
    return {"reason": reason, "homes": results}


def _restore(enroller, root, home, previous, entries):
    """An enroller whose restore takes entries gets them (field-by-field undo); an older 3-argument one does not."""
    try:
        params = inspect.signature(enroller.restore).parameters
    except (TypeError, ValueError):
        params = {}
    if "entries" in params or any(p.kind is p.VAR_KEYWORD for p in params.values()):
        return enroller.restore(root, home, previous, entries=entries)
    return enroller.restore(root, home, previous)


def _entry(row):
    """One open ledger row as an enroller's restore sees it; an unreadable record stays None (proves nothing)."""
    out = {}
    for key in ("requirements", "applied"):
        try:
            out[key] = json.loads(row[key]) if row.get(key) else None
        except (TypeError, ValueError):
            out[key] = None
    return out


def undo(root, *, by="cli"):
    """Withdraw the consent and restore every ledger entry (uninstall, or the user's own undo)."""
    _write_consent(root, "declined", by, _product_version())
    undone = restore_all(root, reason="undo")
    summary = {"consent": "declined", "action": "undone", "clients": [], "undone": undone}
    return {**summary, "user_notice": user_notice(summary)}


# ---------------------------------------------------------------- the user's right to know

def _rows(db, where="", args=(), limit=50):
    return [dict(r) for r in db.execute(
        "SELECT id, at, client, home, action, requirements, trigger, letter, route, reason, restored_at, "
        "restore_result FROM reception_ledger " + where + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()]


def _row_view(row):
    out = {"id": row["id"], "at": _now_iso(row["at"]), "client": row["client"], "home": row["home"],
           "action": row["action"], "requirements": json.loads(row["requirements"] or "[]"),
           "trigger": row["trigger"]}
    for key in ("letter", "route", "reason", "restore_result"):
        if row.get(key):
            out[key] = row[key]
    out["restored"] = row["restored_at"] is not None
    if row["restored_at"] is not None:
        out["restored_at"] = _now_iso(row["restored_at"])
    return out


def status_view(root, *, client=None, limit=50):
    """Read-only: the consent, the ledger (newest first) and the user's own per-home choices."""
    record = consent(root)
    view = {"consent": (record or {}).get("state", "absent")}
    if record:
        view.update(consent_recorded_at=record.get("recorded_at"), consent_by=record.get("by"),
                    product_version=record.get("product_version"), covers=record.get("covers"))
    try:
        db = _ledger(root, write=False)
    except (OSError, ValueError, sqlite3.Error):
        return {**view, "ledger": "unverified"}
    if db is None:
        return {**view, "entries": [], "open_entries": 0, "user_choices": []}
    with closing(db):
        try:
            where, args = ("WHERE client=?", (client,)) if client else ("", ())
            entries = [_row_view(r) for r in _rows(db, where, args, limit)]
            open_count = db.execute("SELECT COUNT(*) FROM reception_ledger WHERE action='enroll' AND restored_at IS "
                                    "NULL" + (" AND client=?" if client else ""), args).fetchone()[0]
            choices = [{"client": r["client"], "home": r["home"], "choice": r["choice"], "source": r["source"],
                        "at": _now_iso(r["at"])} for r in db.execute(
                "SELECT * FROM reception_user_choices" + (" WHERE client=?" if client else "") + " ORDER BY at",
                args).fetchall()]
        except sqlite3.Error:
            return {**view, "ledger": "unverified"}
    return {**view, "entries": entries, "open_entries": open_count, "user_choices": choices,
            "undo": UNDO_HINT["en"], "undo_zh": UNDO_HINT["zh"]}


def for_letter(root, letter):
    """Ledger entries a send of this letter made (for msg status); read-only, [] when none."""
    if not isinstance(letter, str) or not letter:
        return []
    try:
        db = _ledger(root, write=False)
        if db is None:
            return []
        with closing(db):
            return [{k: v for k, v in _row_view(r).items() if k != "home"}
                    for r in _rows(db, "WHERE letter=?", (letter,), 10)]
    except (OSError, ValueError, sqlite3.Error):
        return []


def _homes_by_status(summary):
    groups = {}
    for entry in summary.get("clients") or []:
        for outcome in entry.get("homes") or []:
            groups.setdefault(outcome["status"], []).append((entry.get("label") or entry["client"], outcome))
    return groups


# review.11 (I4, D136): a chat running during install/upgrade reloads the hooks but never registered at SessionStart.
RUNNING_CHATS = {
    "zh": ("已经在运行的聊天要重开一次：引擎会热加载新钩子（xdev diag 里可能出现 CwdChanged 记录），但这些聊天没有在启动时向 "
           "xdev 登记，所以在你把每个这样的聊天重开一次（关闭后重新打开，或续接）之前，xdev 叫不醒它们；它们的来信照常进收件箱，"
           "重开时补提醒。新打开的聊天不受影响。"),
    "en": ("Chats that were already running need one reopen: the engine reloads the new hooks (CwdChanged rows may "
           "appear in xdev diag), but those chats never registered with xdev when they started, so xdev cannot wake "
           "them until you reopen each of them once (close and open again, or resume); their mail still lands in the "
           "inbox and is reminded when they reopen. Newly opened chats are not affected. "),
}


def user_notice(summary):
    """A short plain-language notice (zh, en) the installing AI relays to the user (23b #207)."""
    action = summary.get("action")
    undone = [h for h in (summary.get("undone") or {}).get("homes", [])]
    if action in ("declined", "undone"):
        restored = "、".join(h["home"] for h in undone) or "无"
        restored_en = ", ".join(h["home"] for h in undone) or "none"
        return {"zh": (f"你选择了不让 xdev 为本机 AI 应用配置收信。xdev 已记下这个选择，并按台账把此前在授权下改过的配置恢复原状"
                       f"（{restored}）。之后安装、升级和寄信都不会再自动配置，直到你用 --reception-setup 重新安装或升级。"
                       "查看记录：xdev ai --reception-status。"),
                "en": (f"You chose not to let xdev set up local AI clients to receive xdev notes. xdev recorded this and "
                       f"restored what it had changed under the earlier consent ({restored_en}). Installs, upgrades and "
                       "sends will not set anything up until you install or upgrade with --reception-setup. "
                       "Record: xdev ai --reception-status.")}
    if action == "kept_opt_out":
        return {"zh": ("此前你选择了不让 xdev 为本机 AI 应用配置收信，本次升级保持这个选择，没有改动任何应用配置。"
                       "要改为接入，请用 --reception-setup 重新运行安装或升级。"),
                "en": ("Earlier you chose not to let xdev set up local AI clients for xdev notes; this upgrade keeps "
                       "that choice and changed no client settings. To opt in, run install or upgrade with "
                       "--reception-setup.")}
    if action == "not_run":
        return {"zh": "本次没有配置任何 AI 应用的收信（尚未记录安装授权）。",
                "en": "No client reception was set up this time (no installation consent is recorded)."}
    groups = _homes_by_status(summary)
    done = groups.get("enrolled", []) + groups.get("updated", [])
    same = groups.get("unchanged", [])
    skipped = groups.get("skipped", [])
    blocked = [item for status in groups.values() for item in status if item[1].get("blocked")]
    kept = [item for status in groups.values() for item in status
            if "kept_user_setting" in (item[1].get("requirements") or {}).values()]
    def names(items):
        return "、".join(f"{label}：{o['home']}" for label, o in items) or "无"
    def names_en(items):
        return "; ".join(f"{label}: {o['home']}" for label, o in items) or "none"
    # What changed, from each changed client's own requirement summaries (client-agnostic).
    changed_clients = []
    for entry in summary.get("clients") or []:
        if any(o["status"] in ("enrolled", "updated") for o in entry.get("homes") or []):
            enroller = _REGISTRY.get(entry["client"])
            if enroller:
                changed_clients.append((entry.get("label") or entry["client"], enroller))
    what_zh = "；".join(f"{label}：" + "，".join(r.summary.get("zh", r.name) for r in e.requirements)
                       for label, e in changed_clients)
    what_en = "; ".join(f"{label}: " + ", ".join(r.summary.get("en", r.name) for r in e.requirements)
                        for label, e in changed_clients)
    zh = (f"xdev 已按你对安装的授权，为本机 AI 应用配置了收信。本次新配置或更新：{names(done)}；已配置好、本次未改动：{names(same)}；"
          f"按你此前的选择跳过：{len(skipped)} 个；被组织策略挡住、未改：{len(blocked)} 个。"
          + (f"改了什么：{what_zh}；只改这些项，配置文件里的其他内容不动，每项改动连同原状态都记在台账里。" if changed_clients
             else "本次没有改动任何应用配置。")
          + (f"其中 {len(kept)} 个配置目录里你自己设的放行值（hold/refuse）保留不动。" if kept else "")
          + "为什么风险低：进入聊天的只有固定格式便条（谁寄来、主题、编号、怎么读）；信的正文只在聊天自己运行 msg read 时作为数据读出，"
          "信里要求做的事由收信聊天按它自己的规则判断。以后寄信遇到新的配置目录，或 xdev 学到需要收信配置的新路线，"
          "也会在同一授权下当场配置并记账，不再逐个询问；超出收信范围的事（凭据、提权、替收信方执行）一律拒绝。"
          + (RUNNING_CHATS["zh"] if changed_clients else "已在运行的聊天下次启动或续接时才用上新配置。") + UNDO_HINT["zh"])
    en = (f"Under your authorization of this installation, xdev set up local AI clients to receive xdev notes. Set up "
          f"or updated now: {names_en(done)}; already set up, unchanged: {names_en(same)}; skipped by your earlier "
          f"choice: {len(skipped)}; held by an organization policy and left alone: {len(blocked)}. "
          + (f"What changed: {what_en}; nothing else in those settings files was touched, and each change and its "
             "previous state is in the ledger. " if changed_clients else "No client setting was changed this time. ")
          + (f"In {len(kept)} config folder(s) your own hold/refuse value was kept. " if kept else "")
          + "Why the risk is low: only a fixed note (sender, subject, ID, how to read it) enters a chat; a letter body "
          "is read as data only when the chat itself runs msg read, and anything a letter asks for is judged by the "
          "receiving chat under its own rules. Later, a new config folder met by a send, or a newly learned route that "
          "needs reception setup, is set up under the same consent on the spot and recorded, without asking again; "
          "anything outside reception (credentials, permission escalation, acting for the recipient) is refused. "
          + (RUNNING_CHATS["en"] if changed_clients else "Chats already running use the new setup at their next start "
             "or resume. ") + UNDO_HINT["en"])
    return {"zh": zh, "en": en}


def _product_version():
    try:
        data = json.loads((Path(__file__).resolve().parents[2] / "src" / "product.json").read_text(encoding="utf-8"))
        return data.get("version") if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- entry for product/install.py

def main(argv=None):
    """install.py runs this with the release's own code: setup / restore / status; one JSON line on stdout."""
    parser = argparse.ArgumentParser(prog="reception_consent")
    parser.add_argument("action", choices=("setup", "restore", "status"))
    parser.add_argument("--root", required=True)
    parser.add_argument("--by", choices=("install", "upgrade", "rollback"), default="install")
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--grant", action="store_true")
    choice.add_argument("--decline", action="store_true")
    choice.add_argument("--if-granted", action="store_true")
    parser.add_argument("--reason", choices=("rollback", "uninstall", "opt_out"), default="rollback")
    args = parser.parse_args(argv)
    root = Path(args.root)
    try:
        if args.action == "setup":
            picked = "grant" if args.grant else "decline" if args.decline else "if_granted" if args.if_granted else None
            out = setup(root, by=args.by, choice=picked, product_version=_product_version())
        elif args.action == "restore":
            undone = restore_all(root, reason=args.reason)
            homes = [f"{h['home']}（{h['status']}）" for h in undone["homes"]]
            homes_en = [f"{h['home']} ({h['status']})" for h in undone["homes"]]
            out = {"consent": (consent(root) or {}).get("state", "absent"), "action": "restored", "undone": undone,
                   "clients": [],
                   "user_notice": {
                       "zh": ("已按台账把 xdev 在收信授权下改过的配置恢复原状：" + ("、".join(homes) or "无")
                              + "。收信授权的记录保留；重新升级到支持收信配置的版本时会再次配置。"),
                       "en": ("xdev restored what it had changed for reception, from its ledger: "
                              + ("; ".join(homes_en) or "none")
                              + ". The consent record is kept; upgrading again to a version with reception setup "
                                "sets it up again.")}}
        else:
            out = status_view(root)
        print(json.dumps({"schema": SCHEMA, "ok": True, **out}, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({"schema": SCHEMA, "ok": False, "error": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    raise SystemExit(main())
