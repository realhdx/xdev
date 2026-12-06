"""User-facing, bounded contact checks and control operations."""

from datetime import timedelta
import sqlite3
from src.adapters import recipe_guidance
from src.runtime import mail_contact as contact, messages, outbox, transport


ACTIONS = {"preflight", "availability", "report", "status", "recall", "replace", "correct"}
CARRIERS = ("auto", "direct", "ssh", "github", "relay", "sqs", "nats")
INTENTS = contact.INTENTS


def arguments(actions, status):
    def actor(p):
        for flag in ("client", "session", "profile"):
            p.add_argument("--as-" + flag)
    p = actions.add_parser("preflight", help="Check the exact chat and known availability without sending mail")
    p.add_argument("--to", required=True)
    p.add_argument("--client", required=True)
    p.add_argument("--session", required=True)
    p.add_argument("--profile")
    p.add_argument("--transport", choices=CARRIERS, default="auto")
    actor(p)
    p = actions.add_parser("availability", help="Publish a time-limited availability declaration for your own chat")
    p.add_argument("--state", required=True, choices=contact.STATES)
    p.add_argument("--ttl", type=int, default=900)
    p.add_argument("--reason")
    actor(p)
    for action in ("report", "recall", "replace", "correct"):
        p = actions.add_parser(action)
        p.add_argument("id")
        actor(p)
        p.add_argument("--operation-id")
        p.add_argument("--expected-version", type=int)
        if action == "report":
            p.add_argument("--work-state", choices=("pending", "in_progress", "completed", "blocked"))
            p.add_argument("--reply-intent", choices=("undecided", "will_reply", "no_reply"))
            p.add_argument("--reason")
        else:
            p.add_argument("--transport", choices=CARRIERS, default="auto")
            if action in ("replace", "correct"):
                p.add_argument("--with", dest="replacement_id", required=True)
    status.add_argument("--transport", choices=CARRIERS, default="auto")


def carrier_for(root, peer, selected, previous=None):
    directory = transport.directory(root)
    if directory.same(peer, directory.node):
        return "local"
    if selected != "auto":
        return selected
    if previous:
        return previous
    from src.runtime import mail_routes
    return mail_routes.candidates(root, peer, selected)[0]


def availability_options(observation):
    declared = observation.get("declaration") or {}
    if not declared.get("expired", True) and declared.get("state") in {"busy", "quota_limited", "maintenance"}:
        return ["leave_message", "check_after_declaration_expires"]
    if observation.get("host_observation_stale") is False:
        adapter = observation.get("adapter_state")
        if adapter == "ready":
            return ["use_supported_delivery_mode"]
        if adapter in {"requires_activation", "requires_receiver_binding"}:
            return ["inspect_exact_receiver_setup", "leave_message"]
    if observation.get("host_state") == "unknown":
        if observation.get("observation_request") == "requested":
            return ["check_pending_preflight_later", "leave_message"]
        return ["refresh_preflight", "leave_message"]
    return []


def with_availability_options(observation):
    options = availability_options(observation)
    return {**observation, **({"next_options": options} if options else {})}


def observe(root, actor, target, carrier, *, explicit=False):
    if target is None:
        return contact.cached(root, None)
    observed = contact.cached(root, target, actor=actor)
    if not explicit and not observed["host_observation_stale"]:
        return with_availability_options({**observed, "transport": carrier, "live_check": "cached"})
    receipt = {"checked_at": contact.now()}
    # A fresh, authenticated response was sampled after this local request began.
    earliest_sample = receipt["checked_at"]
    try:
        if carrier == "local":
            fresh = contact.local_probe(root, target)
        elif carrier in ("direct", "ssh"):
            from src.runtime import mail_control_ssh
            checked = mail_control_ssh.call(root,target["device"], {"op": "preflight", "actor": actor, "target": target},
                                            timeout=8 if explicit else 3, direct=carrier == "direct")
            fresh = checked.get("observation") if isinstance(checked, dict) else None
            if isinstance(checked, dict) and checked.get("ok") is False:
                receipt["peer_check_status"] = "unavailable"
                code = checked.get("error_code")
                if isinstance(code, str) and code.isascii() and code.isidentifier() and len(code) <= 80:
                    receipt["peer_error_code"] = code
        elif carrier == "github" and actor:
            from src.runtime import mail_control
            from datetime import datetime, timezone
            cmd = {"op": "preflight", "actor": contact.identity(root, actor), "target": contact.identity(root, target)}
            response = mail_control.latest(root, target["device"], cmd)
            if explicit:
                try:
                    response = mail_control.submit(root, target["device"], cmd)
                except (ValueError, RuntimeError, OSError, sqlite3.Error):
                    receipt["observation_request"] = "unconfirmed"
            evidence = response.get("evidence") or {}
            fresh = evidence.get("observation") or (evidence if evidence.get("source") == "local_host" else None)
            sent_at = response.get("evidence_requested_at")
            earliest_sample = datetime.fromtimestamp(sent_at, timezone.utc).isoformat() if isinstance(sent_at, (int, float)) else None
            receipt.setdefault("observation_request", response.get("status"))
            receipt.update({k: response[k] for k in ("requested_at", "response_observed_at", "earlier_observation")
                            if k in response})
        else:
            fresh = None
        if fresh:
            observed = contact.cached(root, target, actor=actor, refresh=fresh, earliest_sample=earliest_sample)
            if carrier == "github":
                observed.update(status="cached", live_check="cached_peer_report")
            else:
                observed["live_check"] = "sampled"
        else:
            observed["live_check"] = "no_live_check" if not explicit else "unavailable_on_route"
    except (ValueError, RuntimeError, OSError, sqlite3.Error):
        observed["live_check"] = "unavailable_on_route"
    return with_availability_options({**observed, **receipt, "transport": carrier})


def remote_or_local(root, carrier, payload):
    target = payload["target"]
    if carrier == "local":
        from src.runtime import mail_lifecycle
        return mail_lifecycle.apply(root, {k:v for k,v in payload.items() if k != "target"}, expected_target=target)
    if carrier in ("ssh", "direct"):
        from src.runtime import mail_control_ssh
        try:
            return mail_control_ssh.call(root, target["device"], payload, direct=carrier == "direct")
        except (ValueError, OSError, RuntimeError) as exc:
            return {"ok": False, "status": "unconfirmed", "error_code": type(exc).__name__,
                    "source": "paired_control_rpc", "checked_at": contact.now()}
    if carrier == "github":
        from src.runtime import mail_control
        try:
            return mail_control.submit(root, target["device"], payload)
        except (ValueError, OSError, RuntimeError) as exc:
            return {"ok": False, "status": "unconfirmed", "error_code": type(exc).__name__,
                    "source": "private_github_control", "checked_at": contact.now()}
    return {"ok": False, "status":"control_unavailable", "transport": carrier}


def status_checks(root, carrier, command, *, automatic):
    """Use the strongest observation for this ID across the configured control paths."""
    from src.runtime import mail_lifecycle, mail_routes
    command = {"operation_id": mail_lifecycle.HOST_PLACEMENT_QUERY, **command}
    checks = []
    routes = [carrier]
    if automatic and carrier != "local":
        try:
            candidates = mail_routes.candidates(root, command["target"]["device"], "auto")
        except (ValueError, OSError):
            candidates = ()
        for alternative in candidates:
            if alternative in {"github", "ssh", "direct"} and alternative not in routes:
                routes.append(alternative)
    chosen = None
    best = -1
    for route in routes:
        result = remote_or_local(root, route, command)
        checks.append({"transport": route, "status": result.get("status", "unknown")})
        snapshot = result.get("evidence") or result
        rank = int(result.get("status") == "requested")
        if (snapshot.get("ok") is True and snapshot.get("scope") == "recipient_mailbox"
                and snapshot.get("id") == command["id"]):
            if snapshot.get("withdrawn_at") or (snapshot.get("read_at") and snapshot.get("read_scope") == "session"):
                return result, checks
            rank = {"original_session": 5, "current_turn": 5, "next_turn": 4}.get(snapshot.get("host_placement"),
                    3 if snapshot.get("read_at") else 2)
        if rank > best:
            chosen, best = result, rank
    return chosen, checks


def delivery_view(root, identifier, actor, target, submission, previous, recipient_result=None, *, addressed=True):
    from src.runtime.delivery_status import summarize
    observation = recipient_result or {}
    linked = contact.related_reply(root, identifier, actor, target)
    observed, linked = contact.confirmed_delivery(root, identifier, actor, target,
                                                 observation.get("evidence") or observation, linked)
    facts = {**submission, "id": identifier}
    if previous.get("submission_status") and not facts.get("status"):
        facts["status"] = previous["submission_status"]
    for field in ("inbox_status", "session_status", "session_accepted", "delivery_receipt"):
        if field in previous and field not in facts:
            facts[field] = previous[field]
    verdict = summarize(facts, report=previous.get("report"), observation=observed,
                        linked_reply=linked, addressed=addressed)
    record = _record(identifier, observed, linked)
    if record:
        verdict["record"] = record
    return verdict, linked


def _record(identifier, observed, linked):
    """Times and IDs behind this letter's evidence, kept even when the latest probe failed."""
    observed = observed or {}
    record = {}
    if observed.get("ok") is True and observed.get("id") == identifier and observed.get("scope") == "recipient_mailbox":
        for field in ("received_at", "withdrawn_at"):
            if observed.get(field):
                record[field] = observed[field]
        if observed.get("read_at") and observed.get("read_scope") == "session":
            record["read_at"] = observed["read_at"]
    if linked and linked.get("reply_to") == identifier:
        record["reply"] = {key: linked[key] for key in ("id", "received_at", "source") if linked.get(key)}
    return record


def handle(root, args):
    from src.cli.main import _address, _actor
    from src.runtime import mail_lifecycle
    origin = transport.node(root)
    as_device = getattr(args, "as_device", False)
    actor, source = _actor(origin, args.as_client, args.as_session, profile=args.as_profile, as_device=as_device)
    from src.adapters import caller_context
    if (args.action in {"availability", "report", "recall", "replace", "correct"}
            and caller_context.current()["source"] != "unbound" and source not in {"cli_host", "mcp_metadata"}):
        return {"ok": False, "status": "host_chat_identity_required"}
    if args.action == "preflight":
        target = _address(transport.resolve(root,args.to),args.client,args.session,args.profile)
        carrier = carrier_for(root,target["device"],args.transport)
        from src.adapters import sessions
        from src.adapters.delivery_contract import select_delivery
        descriptor = sessions.descriptor(args.client)
        supported = [mode for flag in ("steer", "queue", "idle_only")
                     if (mode := select_delivery(descriptor, **{flag: True})) != "unsupported_requires_binding"]
        observation = observe(root, actor, target, carrier, explicit=True)
        if args.client != target["client"]:
            observation["probed_client"] = target["client"]
            observation["selected_adapter_readiness"] = "unverified"
            if observation.get("next_options") in (["use_supported_delivery_mode"], ["inspect_exact_receiver_setup", "leave_message"]):
                observation["next_options"] = ["check_selected_receiver_adapter"]
        return {"ok": True, "target": target, "preflight": observation,
                "sender_adapter_modes": {"client": args.client, "default": select_delivery(descriptor), "supported": supported,
                                         "queue_requires_explicit_choice": True}}
    if args.action == "availability":
        return contact.report_presence(root,actor,args.state,args.ttl,args.reason)
    if args.action == "report":
        cmd = {"op":"progress","id":args.id,"actor":actor}
        cmd.update({name:getattr(args,name) for name in ("work_state","reply_intent","reason","operation_id","expected_version")
                    if getattr(args,name) is not None})
        return mail_lifecycle.apply(root,cmd)
    details = contact.dispatch(root,args.id,actor,as_device=as_device)
    previous = outbox.status(root,args.id,actor,as_device=as_device)
    if not details:
        if args.action == "status" and not previous.get("ok") and actor:
            own = mail_lifecycle.apply(root,{"op":"status","actor":actor,"id":args.id})
            if own.get("ok"):
                from src.runtime.delivery_status import summarize
                return {**own, "delivery": summarize({"id": args.id}, observation=own)}
        if args.action == "status" and previous.get("ok"):
            delivery, _ = delivery_view(root, args.id, actor, None, {}, previous, addressed=False)
            return {**previous, "query_status": previous["status"], "status": delivery["state"], "delivery": delivery}
        return previous if args.action == "status" else {"ok":False,"status":"outgoing_message_not_found"}
    target = details["recipient"]
    carrier = carrier_for(root, details["peer"], args.transport, previous.get("transport")) if details["peer"] else "unknown"
    checks = []
    if target and actor:
        cmd = {"op":args.action,"actor":contact.identity(root,actor),"target":target,"id":args.id}
        for field in ("operation_id", "expected_version"):
            if getattr(args, field, None) is not None:
                cmd[field] = getattr(args, field)
        if getattr(args,"replacement_id",None):
            replacement = contact.dispatch(root,args.replacement_id,actor)
            if not replacement or not messages.matches_participant(target,replacement["recipient"],exact=True,root=root):
                return {"ok":False,"status":"replacement_outside_exchange"}
            cmd["replacement_id"] = args.replacement_id
        if args.action == "status":
            recipient_result, checks = status_checks(root, carrier, cmd, automatic=args.transport == "auto")
        else:
            recipient_result = remote_or_local(root,carrier,cmd)
    else:
        recipient_result = {"ok":False,"status":"exact_chat_required"}
    if args.action != "status":
        choices = ["check_same_operation_later"] if recipient_result.get("status") in {"requested","unconfirmed"} else []
        return {**recipient_result, "transport": carrier, **({"next_options": choices} if choices else {})}
    if not previous.get("ok"):
        previous = {"ok": True,"status":"outbound_status","id":args.id}
    # A caller can select a different carrier for this status query. Retention belongs to
    # the route that carried the actual letter, even when a different route is available.
    original_route = previous.get("transport") or details["submission"].get("transport")
    if original_route == "github" and details["peer"]:
        from src.runtime import github_mail
        try:
            previous["transport_retention"] = github_mail.retention_for(root, details["peer"], args.id)
        except (KeyError, OSError, RuntimeError, ValueError, sqlite3.Error):
            previous["transport_retention"] = {"state": "unknown", "source": "private_github_mailbox"}
    submission = details["submission"]
    delivery, linked = delivery_view(root, args.id, actor, target, submission, previous, recipient_result,
                                     addressed=bool(target) and submission.get("return_channel") != "tool_result")
    observation = recipient_result.get("evidence") or recipient_result
    if observation.get("withdrawn_at"):
        previous["available_to_addressed_chat"] = False
        previous["current_mailbox_state"] = "withdrawn"
    if linked:
        choices = []
    elif observation.get("withdrawn_at") or observation.get("reply_intent") == "no_reply":
        choices = ["no_further_wait_needed"]
    elif observation.get("work_state") == "completed" and observation.get("reply_intent") != "will_reply":
        choices = ["review_reported_completion"]
    elif observation.get("work_state") == "blocked":
        choices = ["review_recipient_report"]
    elif delivery["retry"] == "check_same_id":
        choices = ["check_same_message_id_later"]
    elif delivery["retry"] == "retry_same_id":
        choices = ["retry_same_id"]
    else:
        choices = []
    if delivery["state"] == "pending_wake":
        # Only the recipient's own records explain a pending letter. A same-device letter can
        # show the current retry row; a remote recipient's schedule is not visible from here.
        if submission.get("transport") == "local" and transport.directory(root).same(details["peer"], origin):
            from src.runtime import wake_recovery
            previous["recipient_wake"] = wake_recovery.schedule(root, args.id, route="local") or {"state": "not_found"}
        declared = contact.declaration(root, actor, target) if actor else None
        if declared:
            previous["recipient_declaration"] = declared
    return {**previous, "query_status": previous["status"], "status": delivery["state"], "delivery": delivery,
            "dispatch": details, "recipient_observation": recipient_result, "recipient_checks": checks,
            "linked_reply": linked, "reply_evidence": "linked_reply_received" if linked else "unverified",
            "queried_at": contact.now(), **({"next_options": choices} if choices else {})}



_CONFIRMED = {
    "submitted": "Carrier accepted the letter; recipient mailbox delivery is unconfirmed.",
    "pending_wake": "Recipient mailbox has the letter; the addressed chat's read is unconfirmed.",
    "queued": "Host queued the notice for a later turn; the addressed chat's read is unconfirmed.",
    "accepted": "The original chat accepted the notice; reading and work are unconfirmed.",
    "read": "The addressed chat read the letter. Work or a reply requires separate evidence.",
    "replied": "A substantive reply linked to this letter has arrived.",
    "withdrawn": "The original letter was withdrawn.",
    "mailbox_received": "Mailbox delivery is confirmed.",
    "failed": "Delivery failed on this attempt.",
    "unknown": "The delivery outcome is unconfirmed.",
}


def unsupported_mode_guidance(client, reply_to=None, reply_id=None):
    from src.adapters import sessions
    from src.adapters.delivery_contract import select_delivery
    message = "Check the exact address with msg preflight and inspect sender_adapter_modes."
    if not client or select_delivery(sessions.descriptor(client), queue=True) != "queue":
        return {"next_action": message}
    if reply_to and reply_id:
        return {"next_action": message + " If delayed delivery is acceptable, use retry_args_prefix with the original text. Replace the previous delivery mode and keep the other options.",
                "retry_args_prefix": ["msg", "reply", reply_to, "--queue", "--id", reply_id]}
    return {"next_action": message + " If delayed delivery is acceptable, retry this letter with --queue and the same ID."}


def _unsent_next(error):
    fixes = {
        "RETURN_ENDPOINT_REQUIRED": "Identify the sending chat's callback. For an initial bounded exchange, --wait-reply can receive the response in the calling chat.",
        "REPLY_SOURCE_NOT_FOUND": "Verify the original message ID in the addressed recipient's inbox.",
        "REPLY_ENDPOINT_REQUIRED": "The original letter has no return address. Confirm its author's exact callback before binding a reply route.",
        "REPLY_DESTINATION_MISMATCH": "Resolve the destination against the original letter's saved return address.",
        "MESSAGE_RECALLED": "The original letter was withdrawn. Check its replacement, if supplied.",
    }
    return fixes.get(error, "Resolve the reported submission error before retrying.")


PENDING_WAKE_NEXT = ("This letter is in the recipient mailbox. The latest check did not confirm admission by the "
                     "original chat. If the recipient still needs to take over, check this ID for later status.")
_OBSTACLES = {"requires_activation", "requires_receiver_binding"}
_UNAVAILABLE = {"busy", "maintenance", "quota_limited"}
REPLAY_DECLARATION = "_replay_declaration"


def _declared(result, *, current=None):
    """Only the recipient's unexpired, time-limited declaration explains a delay; silence explains nothing.

    "expired" was computed when the declaration was read, so its end time is also compared with this
    result's time. A replayed group copy carries its send-time preflight from the batch journal; that
    snapshot is history, and only the declaration read for the replay counts.
    """
    preflight = {} if result.get("previously_accepted") else (result.get("preflight") or {})
    declared = current or result.get("recipient_declaration") or preflight.get("declaration") or {}
    ends = contact._timestamp(declared.get("expires_at_local_bound") or declared.get("expires_at"))
    as_of = contact._timestamp(result.get("queried_at") or contact.now())
    if (declared.get("source") != "recipient_declaration" or declared.get("expired") is not False
            or declared.get("state") not in _UNAVAILABLE
            or not ends or not as_of or ends <= as_of):
        return None
    return {key: declared[key] for key in ("state", "reason", "observed_at", "expires_at", "expires_at_local_bound", "source")
            if declared.get(key)}


def _wake_retry(result, submission, attempt, received, as_of, observed_at):
    """A retry reported at send time is history. Only a row read now describes the present."""
    recovery = submission.get("wake_recovery") or {}
    scheduled = recovery.get("scheduled") if type(recovery.get("scheduled")) is bool else None
    row = result.get("recipient_wake") or {}
    current = row.get("state")
    retry = {"scheduled": scheduled, "as_of": as_of}
    if scheduled is not None:
        retry["reported_at"] = attempt.get("observed_at") or observed_at
        if recovery.get("worker"):
            retry["worker_at_report"] = recovery["worker"]
    until = row.get("until")
    if not until and contact._timestamp(received):
        from src.runtime.wake_recovery import WINDOW
        until = (contact._timestamp(received) + timedelta(seconds=WINDOW)).isoformat(timespec="milliseconds")
    if scheduled or current in {"pending", "claimed"}:
        retry["until"] = until
    local_deadline = contact._timestamp(until)
    if not row and submission.get("transport") != "local":
        # Sender observation follows recipient arrival; its clock provides a conservative upper bound.
        from src.runtime.wake_recovery import WINDOW
        reported = contact._timestamp(attempt.get("observed_at") or observed_at)
        local_deadline = reported + timedelta(seconds=WINDOW) if reported else None
    checked = contact._timestamp(as_of)
    ended = local_deadline and checked and checked >= local_deadline
    if "until" in retry and ended:
        retry["state"] = "window_ended"
    elif current == "pending":
        retry.update(state="pending", due_at=row.get("due_at"))
    elif current == "claimed":
        retry["state"] = "attempt_claimed"
    elif current == "unverified":
        retry["state"] = "unknown"
    elif current not in {None, "not_found"}:
        retry.update(state="stopped", stop_code=current)
    elif scheduled:
        # A missing row is unknown, not "never scheduled": expired rows are deleted.
        retry["state"] = "unknown" if current == "not_found" else "not_observed"
    else:
        retry["state"] = "not_scheduled" if scheduled is False else "not_reported"
    return retry


def _pending_view(result, submission, dispatch):
    """Inbox, native route, retry and latest check side by side, each with its own time."""
    identifier = result.get("id")
    as_of = result.get("queried_at") or contact.now()
    record = (result.get("delivery") or {}).get("record") or {}
    attempt = submission.get("native_attempt") or {}
    report = result.get("report") if isinstance(result.get("report"), dict) else {}
    observed_at = dispatch.get("submission_observed_at")
    received = record.get("received_at") or attempt.get("inbox_received_at")
    inbox = {"status": "received", "received_at": received,
             "source": ("recipient_mailbox" if record.get("received_at") else "send_result" if received
                        else "carrier_report" if report.get("inbox_status") == "received" else "submission")}
    if attempt:
        route = {key: attempt[key] for key in ("transport", "client", "delivery_mode", "status", "error_code",
                                               "diagnostic_code", "outcome", "observed_at") if key in attempt}
    elif report.get("message_id") == identifier and report.get("session_status"):
        # A strict v1 carrier report holds only codes, without the recipient's observation time.
        route = {"transport": submission.get("transport"), "client": submission.get("client"),
                 "status": report["session_status"], "source": "carrier_report", "observed_at": None}
    else:
        # Letters recorded before native_attempt existed keep only their summary codes.
        route = {"transport": submission.get("transport"), "client": submission.get("client"),
                 "status": contact._code(submission.get("session_status")) or "unknown",
                 "source": "submission_record", "observed_at": observed_at}
        if contact._code(submission.get("error_code"), upper=True):
            route["error_code"] = submission["error_code"]
    route = {key: value for key, value in route.items() if value is not None or key == "observed_at"}
    raw = result.get("recipient_observation")
    if isinstance(raw, dict):
        checked = raw.get("evidence") or raw
        verified = (checked.get("ok") is True and checked.get("id") == identifier
                    and checked.get("scope") == "recipient_mailbox")
        last = {"kind": "recipient_mailbox", "at": as_of,
                "result": ("device_read_only" if verified and checked.get("read_scope") == "device"
                           else "in_mailbox_unread" if verified else "unconfirmed")}
        if not verified and contact._code(raw.get("status")):
            last["status"] = raw["status"]
    else:
        last = {"kind": "native_attempt", "at": route.get("observed_at"),
                "result": route.get("status") if route.get("status") != "unknown" else "unconfirmed"}
    return {"inbox": inbox, "native_route": route,
            "wake_retry": _wake_retry(result, submission, attempt, received, as_of, observed_at), "last_check": last}


def _guide_letter(result, args, *, group_preflight_rejected=False, group_copy=False):
    current = result.pop(REPLAY_DECLARATION, None)
    state = (result.get("delivery") or {}).get("state")
    identifier = result.get("id")
    if state not in _CONFIRMED or not identifier or result.get("scope") == "recipient_mailbox":
        return
    dispatch = result.get("dispatch") or {}
    submission = dispatch.get("submission") or result
    target = result.get("recipient_identity") or dispatch.get("recipient")
    intent = result.get("communication_intent") or dispatch.get("intent") or getattr(args, "intent", None)
    guidance = {"confirmed": _CONFIRMED[state]}
    result["follow_up"] = guidance
    record = (result.get("delivery") or {}).get("record") or {}
    if state in {"read", "replied"} and record.get("read_at"):
        guidance["read"] = {"at": record["read_at"], "scope": "session"}
    if state == "replied" and record.get("reply"):
        guidance["reply"] = record["reply"]

    if state in {"replied", "withdrawn", "mailbox_received"}:
        return
    observed = result.get("recipient_observation") or {}
    observed = observed.get("evidence") or observed
    if (observed.get("ok") is not True or observed.get("id") != identifier
            or observed.get("scope") != "recipient_mailbox"):
        observed = {}
    work, reply = observed.get("work_state"), observed.get("reply_intent")
    if work or reply:
        guidance["recipient_report"] = {k: observed[k] for k in ("work_state", "reply_intent") if observed.get(k)}
    if work == "blocked" or reply == "no_reply" or (work == "completed" and reply != "will_reply"):
        return

    explicit_actor = []
    for field in ("client", "session", "profile"):
        value = getattr(args, "as_" + field, None) or getattr(args, "from_" + field, None)
        if value:
            explicit_actor.extend(["--as-" + field, value])
    status_args = ["msg", "status", identifier, *explicit_actor]
    if getattr(args, "as_device", False):
        status_args.append("--as-device")

    error = submission.get("error_code")
    unsent = state == "failed" and submission.get("inbox_status") == "not_attempted"
    if target and (state == "pending_wake" or (unsent and error == "DELIVERY_MODE_UNSUPPORTED")):
        delivery_client = submission.get("client") or result.get("client") or target["client"]
        probe = ["msg", "preflight", "--to", target["device"], "--client", delivery_client,
                 "--session", target["session"], *explicit_actor]
        profile = target.get("codex_home") or target.get("claude_home")
        if profile:
            probe.extend(["--profile", profile])
        guidance["check_receiver_args"] = probe
    if unsent:
        guidance["confirmed"] = "This attempt stopped before mailbox submission."
        guidance["reason"] = contact._code(error, upper=True) or contact._code(submission.get("status")) or "not_submitted"
        if error == "DELIVERY_MODE_UNSUPPORTED":
            parent = getattr(args, "reply_to", None) if not group_copy and getattr(args, "action", None) == "send" else None
            client = submission.get("client") or (target or {}).get("client")
            options = unsupported_mode_guidance(client, parent, identifier)
            guidance["next"] = options["next_action"]
            if "retry_args_prefix" in options:
                guidance["retry_args_prefix"] = options["retry_args_prefix"]
        else:
            guidance["next"] = _unsent_next(guidance["reason"])
        if error != "MESSAGE_RECALLED" and not group_preflight_rejected:
            guidance["reuse_id"] = identifier
        return

    if state == "read" and intent not in {"request_reply", "request_action"} and reply != "will_reply":
        return
    guidance["status_args"] = status_args
    if state == "failed":
        guidance["next"] = ("Check this ID before retrying. If no copy was submitted, resolve the reported "
                            "cause and reuse this ID.")
    elif state == "unknown":
        guidance["next"] = "Check this ID before acting. An uncertain send can already have reached the recipient."
    elif state == "queued":
        guidance["next"] = "Keep the existing queue item. Check this ID later if the task needs a read or reply."
    elif state == "pending_wake":
        native = submission.get("session_status")
        # The send result drops the top-level native error; the stored attempt keeps its code.
        error = (submission.get("native_attempt") or {}).get("error_code") or error
        if native in _OBSTACLES or error == "SESSION_RECEIVER_NOT_REGISTERED":
            guidance["reason"] = native if native in _OBSTACLES else error
        guidance.update(_pending_view(result, submission, dispatch))
        guidance["next"] = PENDING_WAKE_NEXT
        if target:
            diagnostic = result.get("recipe_signal") or (submission.get("native_attempt") or {}).get("recipe_signal")
            detail = recipe_guidance.sender_feedback(diagnostic, delivery_client, target["session"], identifier)
            if detail:
                guidance["recipe_feedback"] = detail
        declared = _declared(result, current=current)
        if declared:
            if group_copy:
                declared.pop("reason", None)
            guidance["declaration"] = declared
            clock = " on its own clock" if declared.get("expires_at_local_bound") else ""
            guidance["next"] += f" The addressed chat declared itself {declared['state']} until {declared['expires_at']}{clock}."
    elif state == "read":
        guidance["next"] = ("The recipient plans to reply. Check this ID later for the linked reply."
                            if reply == "will_reply" else
                            "Read is confirmed. Check this ID later for the requested reply or work report.")
    elif intent in {"inform", "invite"}:
        guidance["next"] = "Report the confirmed stage. Check this ID later only if the task needs more evidence."
    else:
        guidance["next"] = ("When the task needs a read, reply or action, recheck this ID after a bounded interval. "
                            "If still pending, report the observed stage and obstacle. Keep the same letter.")


def guide(result, args):
    """Add current guidance to the public result, including each independent group copy."""
    if "deliveries" in result:
        for item in result["deliveries"]:
            _guide_letter(item, args, group_copy=True,
                          group_preflight_rejected=result.get("status") == "group_preflight_rejected")
    else:
        _guide_letter(result, args)
