"""P4 (5): honest wake status for senders, client-agnostic, and the receiver's report of a real-time announcement.

Rule (acceptance item 1a; R06 / D124): woken=true only when the receiver reported a real-time reminder that
this letter's arrival caused, with its source and time, and nothing shows the chat failed to take it up in time. A
read proven to precede any reminder is read_without_wake. Missing evidence alone is unconfirmed. A start-only reminder is
reminded_on_next_start, one reminded later (a cd backlog check, or swept up by another letter's event) is
reminded_later, and when the receiver cannot say (an older peer, a ledger row without a cause, a route with no report,
an admission whose placement or time is unverified) the answer is woken='unconfirmed' with its own reason.

The take-up window applies to every kind of reminder (refute4 X2), not only Claude's: an immediate admission into the
current turn (Codex send_now, an OpenCode or dsh steer, a portable host's current_turn ack) counts as a wake only
while the chat is inside TAKE_UP_SECONDS (claude_hook_state, the same 120 s) of it or took the letter up within that
window; still unread after it is admitted_not_taken_up, read or answered only later admitted_read_late (both
'unconfirmed', with both times). A host's admission ACK does not show that the chat ran (model_status unverified), for
example while it is paused out of quota. The chat's own receipt tool (official Channels) is itself the take-up.

Remote report, negotiated so neither side breaks: a sender that understands the report asks with operation_id
QUERY_V2 in one extra status query (only for a Claude chat over a synchronous control route, ssh or
direct). A receiver that knows the marker answers with host_placement plus wake_source; an older receiver treats
the marker as opaque, answers without wake_source, and the sender reports 'unconfirmed'. An older sender never
sends the marker, so it never receives the new field its strict schema would reject.

R06: this sender asks with QUERY_V2 and gets every announcement with its recorded cause plus the receiver's clock
(observed_at). An older sender still asks with QUERY (v1) and gets only the v1 keys, filled conservatively by the
receiver (claude_hook_state.v1_report), so its route-only rule cannot report a later reminder as a wake. An older
receiver does not know QUERY_V2 and answers without wake_source: the sender then says 'unconfirmed'.

wake_source = {announced: bool, signal_recorded: bool, first_route: <route>, first_announced_at: <ISO time>,
               routes: [<route>...],
               announcements: [{route, at, cause}...],   (v2 only; in time order, at most 8)
               observed_at: <ISO time>,                   (v2 only; the receiver's clock when it answered)
               replied_at: <ISO time>}                    (v2 only; when the addressed chat first replied to this
                                                           letter, on the receiver's clock; refute1 B1)
(the receiver's claude_hook_announcements ledger and its own reply dispatch; no letter text, no paths)
"""
from datetime import datetime

QUERY = "xdev.status.wake-source.v1"
QUERY_V2 = "xdev.status.wake-source.v2"
QUERIES = (QUERY, QUERY_V2)
KEYS = ("announced", "signal_recorded", "first_route", "first_announced_at", "routes")
KEYS_V2 = KEYS + ("announcements", "observed_at", "replied_at")
HONEST_READ = ("read_without_wake", "reminded_on_next_start", "read_wake_source_unverified")


def reply_time(root, identifier, receiver):
    """Receiver side (R06, refute1 B1): when the addressed chat first replied to this letter, as an ISO time on this
    device's clock, from its confirmed reply dispatch (mail-contact dispatches, parent = the letter); None when unknown.

    A chat can answer from the inbox listing without msg read; its reply time then stands in for the read time when
    the sender judges whether a realtime reminder was taken up in time. Read-only and best effort."""
    try:
        if not identifier or not isinstance(receiver, dict):
            return None
        from src.runtime import mail_contact
        return mail_contact.first_reply_at(root, identifier, receiver)
    except Exception:
        return None


def local_facts(root, receiver, seq, *, version=1, read_at=None, received_at=None, identifier=None):
    """Receiver side: the announcement facts of one letter for a Claude chat on this device, or None.

    version 2: every announcement with its cause, the receiver's clock and the chat's own reply time. version 1 (an
    older sender): the v1 keys, filled conservatively (claude_hook_state.v1_report) from this receiver's own
    verdict."""
    try:
        if not isinstance(receiver, dict) or receiver.get("client") != "claude":
            return None
        from src.adapters import claude_hook_state
        from src.runtime import messages
        with messages._database(root, write=False) as db:
            view = claude_hook_state.notice_view(db, receiver["session"], seq)
        if not view:
            return None
        replied = reply_time(root, identifier, receiver)
        if replied:
            view["replied_at"] = replied
        if version >= 2:
            return {k: view[k] for k in KEYS_V2 if k in view}
        return claude_hook_state.v1_report(view, read_at=read_at, received_at=received_at)
    except Exception:
        return None


def _time(at):
    if at is not None and (not isinstance(at, str) or len(at) > 64 or datetime.fromisoformat(at).tzinfo is None):
        raise ValueError("Invalid peer wake time")


def check(value):
    """Sender side (strict, like the rest of the lifecycle response): raise ValueError on anything unexpected."""
    from src.adapters import claude_hook_state
    if not isinstance(value, dict) or set(value) - set(KEYS_V2):
        raise ValueError("Invalid peer wake source")
    for key in ("announced", "signal_recorded"):
        if key in value and type(value[key]) is not bool:
            raise ValueError("Invalid peer wake source flag")
    if "first_route" in value and value["first_route"] not in claude_hook_state.ROUTES:
        raise ValueError("Unknown peer wake route")
    routes = value.get("routes", [])
    if not isinstance(routes, list) or len(routes) > 8 or any(r not in claude_hook_state.ROUTES for r in routes):
        raise ValueError("Invalid peer wake routes")
    _time(value.get("first_announced_at"))
    _time(value.get("observed_at"))
    _time(value.get("replied_at"))
    items = value.get("announcements", [])
    if not isinstance(items, list) or len(items) > claude_hook_state.ANNOUNCEMENTS_MAX:
        raise ValueError("Invalid peer wake announcements")
    for item in items:
        if (not isinstance(item, dict) or set(item) != {"route", "at", "cause"}
                or item["route"] not in claude_hook_state.ROUTES or item["cause"] not in claude_hook_state.CAUSES
                or item["at"] is None):
            raise ValueError("Invalid peer wake announcement")
        _time(item["at"])
    return value


def sender_query(command):
    """The extra status query a sender makes for the wake report (R06: v2, with causes)."""
    return {**command, "operation_id": QUERY_V2}


def _stamp(value):
    """Only zoned ISO instants are comparable, even on a single host."""
    _time(value)
    if value is None:
        raise ValueError("Missing wake time")
    return datetime.fromisoformat(value).timestamp()


def _mailbox_view(observation, submission):
    """The envelope and inner payload must refer to the very same letter."""
    letter = submission.get("id")
    if not isinstance(letter, str) or not letter or not isinstance(observation, dict):
        return {}
    obs = observation.get("evidence", observation)
    if (not isinstance(obs, dict) or obs.get("ok") is not True or obs.get("scope") != "recipient_mailbox"
            or obs.get("id") != letter or observation.get("id", letter) != letter
            or observation.get("ok", True) is not True):
        return {}
    return obs


def merge(chosen, extra, identifier=None):
    """Join two observations of one mailbox row without reusing another letter's timing or mutating either input."""
    try:
        target = chosen.get("evidence", chosen)
        key = {"id": identifier if identifier is not None else target.get("id")}
        base, snap = _mailbox_view(chosen, key), _mailbox_view(extra, key)
        if not base or not snap or not isinstance(snap.get("wake_source"), dict):
            return chosen
        check(snap["wake_source"])
        for name in ("sender_endpoint", "recipient_endpoint", "recipient_identity", "target", "author"):
            if name in base and name in snap and base[name] != snap[name]:
                return chosen
        merged = dict(base)
        for name in ("received_at", "withdrawn_at"):
            if snap.get(name):
                if base.get(name) and _stamp(base[name]) != _stamp(snap[name]):
                    return chosen
                merged[name] = snap[name]
        if snap.get("withdrawn_at"):
            merged["replacement_id"] = snap.get("replacement_id")
        if snap.get("read_at"):
            if snap.get("read_scope") not in ("device", "session"):
                return chosen
            if base.get("read_at") and base.get("read_scope") == snap["read_scope"]:
                if _stamp(base["read_at"]) != _stamp(snap["read_at"]):
                    return chosen
            elif not base.get("read_at") or snap["read_scope"] == "session":
                merged.update(read_at=snap["read_at"], read_scope=snap["read_scope"])
        if snap.get("host_placement") and not base.get("host_placement"):
            merged["host_placement"] = snap["host_placement"]
        merged["wake_source"] = snap["wake_source"]
        return {**chosen, "evidence": merged} if "evidence" in chosen else merged
    except (ValueError, TypeError, OverflowError, OSError, AttributeError):
        return chosen


def _unknown(reason, **facts):
    return {"woken": "unconfirmed", "retry": "none", "reason": reason, **facts}


def _ledger_verdict(outcome, obs, state, hs):
    """A real-time reminder and its causal window must be observable on the receiving clock."""
    notice = obs.get("hook_notice") or obs.get("wake_source")
    if (not isinstance(notice, dict) or notice.get("announced") is not True
            or notice.get("signal_recorded") is False or obs.get("withdrawn_at")
            or outcome.get("wake_source") != "receiver_announcement_ledger"):
        return _unknown("realtime_time_unreported")
    check({k: notice[k] for k in KEYS_V2 if k in notice})
    received, observed = _stamp(obs.get("received_at")), _stamp(notice.get("observed_at"))
    route, at = outcome.get("wake_route"), outcome.get("announced_at")
    stamp = _stamp(at)
    items = hs._announcement_items(notice)
    if (route not in hs.ARRIVAL_ROUTES or not received <= stamp <= observed
            or stamp - received > hs.ARRIVAL_WINDOW_SECONDS
            or any(not received <= _stamp(i["at"]) <= observed for i in items)
            or not any(i["route"] == route and i["at"] == at and i["cause"] == "arrival"
                       for i in hs._reminders(items))):
        return _unknown("realtime_time_unreported")
    if items and (notice.get("first_route", items[0]["route"]) != items[0]["route"]
                  or _stamp(notice.get("first_announced_at", items[0]["at"])) != _stamp(items[0]["at"])):
        return _unknown("realtime_time_unreported")
    times = []
    if obs.get("read_scope") == "session" and obs.get("read_at") is not None:
        times.append(_stamp(obs["read_at"]))
    if notice.get("replied_at") is not None:
        times.append(_stamp(notice["replied_at"]))
    if not times and (state in ("read", "replied") or outcome["reason"] == "woken_realtime"):
        return _unknown("realtime_take_up_unreported")
    if any(t < stamp or t > observed for t in times) or min(times or [observed]) - stamp > hs.TAKE_UP_SECONDS:
        return _unknown("realtime_take_up_unreported")
    return outcome


def with_channel_proof(root, identifier, target, submission):
    """Read-only local status enrichment after dispatch authorization. Keep the original attempt intact."""
    try:
        import re
        attempt = submission.get("native_attempt") or {}
        digest = attempt.get("channel_event_id")
        client, session = target.get("client"), target.get("session")
        physical = {"claude": "claude", "claude-channel": "claude",
                    "workbuddy": "workbuddy", "codebuddy-channel": "workbuddy"}
        if (client not in physical or physical.get(attempt.get("client")) != physical[client]
                or not identifier or not session or not isinstance(digest, str)
                or not re.fullmatch("[a-f0-9]{64}", digest)
                or submission.get("inbox_status") != "received" or attempt.get("transport") != "local"
                or attempt.get("replayed") or attempt.get("promotion") or attempt.get("repeat_suppressed")
                or attempt.get("read_status") == "explicit_native_tool_receipt"
                or not (attempt.get("error_code") in ("OFFICIAL_CHANNEL_NO_NATIVE_ACK",
                                                      "OFFICIAL_CHANNEL_TRANSPORT_UNVERIFIED")
                        or attempt.get("status") == "already_admitted"
                        and attempt.get("outcome") in ("unconfirmed", "accepted"))):
            return submission
        from src.adapters import official_channel
        proof = official_channel.channel_proof(root, identifier, session, client=physical[client])
        if (proof and proof.get("channel_event_id") == digest and proof.get("message_id") == identifier
                and proof.get("session") == session and proof.get("client") == physical[client]
                and proof.get("read_status") == "explicit_native_tool_receipt"
                and _stamp(proof["channel_received_at"]) == _stamp(attempt["inbox_received_at"])):
            keys = ("channel_received_at", "channel_dispatched_at", "channel_receipt_at")
            return {**submission, "resolved_channel_receipt": {**{k: proof[k] for k in keys}, "id": identifier}}
    except (AttributeError, TypeError, KeyError, ValueError, OverflowError, OSError):
        pass
    return submission


def _native(outcome, state, submission, obs, as_of, reply, hs):
    from src.runtime import mail_contact
    attempt = submission.get("native_attempt") or {}
    taken = state in ("read", "replied") or outcome["reason"] == "already_read"
    unknown = "read_wake_source_unverified" if taken else "admission_time_unreported"
    receipt = submission.get("delivery_receipt") or {}
    stage = attempt.get("stage")
    status = attempt.get("status") or ""
    resolved = submission.get("resolved_channel_receipt") or {}
    delayed = (resolved.get("id") == submission.get("id") and bool(attempt.get("channel_event_id"))
               and attempt.get("transport") == "local" and taken)
    tool = delayed or attempt.get("read_status") == "explicit_native_tool_receipt"
    # A queue request allows deferral. Only an observed queue result proves it.
    if ("next_turn" in (stage, attempt.get("placement"), receipt.get("scope"), obs.get("host_placement"))
            or any(s in ("queued", "already_queued") for s in
                   (state, status, submission.get("status"), submission.get("session_status")))):
        return _unknown(unknown if taken else "queued_next_turn")
    if attempt.get("outcome") != "accepted" and not delayed:
        if taken and "already_read" in (status, submission.get("session_status")):
            return {"woken": False, "retry": "none", "reason": "read_without_wake"}
        return _unknown(unknown)
    admitted = attempt.get("observed_at")
    queue_mode = "queue" in (attempt.get("delivery_mode"), submission.get("requested_delivery_mode"))
    if (not tool and (queue_mode or stage != "current_turn" or attempt.get("placement") in ("unverified", "original_session"))
            or not delayed and receipt.get("scope", stage) != stage):
        return _unknown(unknown if taken else "admitted_placement_unverified",
                        admitted_at=admitted, placement="unverified")
    if (obs.get("withdrawn_at") or attempt.get("replayed") or attempt.get("promotion")
            or attempt.get("repeat_suppressed") or status.startswith("already_") and not tool
            or not delayed and submission.get("session_accepted") is False):
        return _unknown(unknown)
    if not submission.get("id") or not admitted or not attempt.get("started_at"):
        return _unknown(unknown)
    checked = mail_contact.now() if as_of is None else as_of
    start, end, now = _stamp(attempt["started_at"]), _stamp(admitted), _stamp(checked)
    if not start <= end <= now or end - start > hs.ARRIVAL_WINDOW_SECONDS:
        return _unknown(unknown)
    local = attempt.get("transport") == "local"
    received = obs.get("received_at") or attempt.get("inbox_received_at")
    if (obs.get("received_at") and attempt.get("inbox_received_at")
            and _stamp(obs["received_at"]) != _stamp(attempt["inbox_received_at"])):
        return _unknown(unknown)
    if local and received and not start <= _stamp(received) <= end:
        return _unknown(unknown)
    when = admitted
    if tool:
        # Only the correlated official tool receipt is itself evidence of take-up.
        evidence = resolved if delayed else attempt
        arrival, sent, ack = (_stamp(evidence.get(k)) for k in
                              ("channel_received_at", "channel_dispatched_at", "channel_receipt_at"))
        if (not arrival <= sent <= ack or sent - arrival > hs.ARRIVAL_WINDOW_SECONDS
                or ack - sent > hs.TAKE_UP_SECONDS or received and _stamp(received) != arrival
                or local and not start <= arrival <= ack <= (now if delayed else end)):
            return _unknown(unknown)
        when = evidence["channel_dispatched_at"]
    else:
        # The ACK is an upper bound on when admission happened, never its lower bound.
        # Measure elapsed times only within one clock. A status refresh is not a read.
        bounds = []
        facts = {"admitted_at": admitted}
        if obs.get("read_scope") == "session" and obs.get("read_at") is not None:
            read = _stamp(obs["read_at"])
            if received is None or read < _stamp(received) or local and not end <= read <= now:
                return _unknown("admitted_take_up_unreported", **facts)
            bounds.append(read - _stamp(received))
            facts["read_at"] = obs["read_at"]
        if isinstance(reply, dict) and (reply.get("first_received_at") or reply.get("received_at")):
            reply_at = reply.get("first_received_at") or reply["received_at"]
            arrival = _stamp(reply_at)
            if (reply.get("reply_to", submission["id"]) != submission["id"] or reply.get("withdrawn_at")
                    or reply.get("kind", "reply") != "reply" or not end <= arrival <= now):
                return _unknown("admitted_take_up_unreported", **facts)
            bounds.append(arrival - start)
            facts["reply_received_at"] = reply_at
        if bounds:
            if min(bounds) > hs.TAKE_UP_SECONDS:
                return _unknown("admitted_read_late", **facts)
        elif taken:
            return _unknown("admitted_take_up_unreported", **facts)
        elif now - start > hs.TAKE_UP_SECONDS:
            return _unknown("admitted_not_taken_up", checked_at=checked, **facts)
    return {**outcome, "reason": "admitted_then_read" if taken else "admitted",
            "announced_at": when, "wake_source": "receiver_admission"}


def honest(outcome, state, submission, *, observation=None, as_of=None, reply=None):
    """Gate positive outcomes on a consistent, letter-specific causal record. Never infer a wake on error."""
    if not isinstance(outcome, dict) or outcome.get("woken") is not True:
        return outcome
    reason = outcome.get("reason")
    ledger = reason in ("woken_realtime", "woken_realtime_unread")
    try:
        from src.adapters import claude_hook_state as hs
        submission = submission or {}
        obs = _mailbox_view(observation, submission)
        if ledger:
            return _ledger_verdict(outcome, obs, state, hs)
        if reason in ("admitted", "already_read"):
            candidate = (observation or {}).get("evidence") or observation or {}
            if candidate.get("scope") == "recipient_mailbox" and not obs:
                return _unknown("read_wake_source_unverified")
            return _native(outcome, state, submission, obs, as_of, reply, hs)
    except (AttributeError, TypeError, KeyError, ValueError, OverflowError, OSError):
        pass
    return _unknown("realtime_time_unreported" if ledger else "read_wake_source_unverified")


def listener_passthrough(outcome, state, submission):
    """Unread letters: pass the receiver's listener_state (watch_expected / watch_lost_after_cd / watch_unconfirmed)."""
    try:
        from src.adapters import claude_hook_state
        attempt = (submission or {}).get("native_attempt") or {}
        listener = attempt.get("listener_state") or ((submission or {}).get("session_notification") or {}).get("listener_state")
        if (state == "pending_wake" and isinstance(outcome, dict) and "listener_state" not in outcome
                and outcome.get("woken") is not True and listener in claude_hook_state.WATCH_STATES):
            return {**outcome, "listener_state": listener}
    except Exception:
        pass
    return outcome
