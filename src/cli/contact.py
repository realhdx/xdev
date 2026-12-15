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
        if adapter == "binding_unverified":
            return ["inspect_exact_receiver_setup", "leave_message"]
        if adapter == "not_ready":
            if observation.get("adapter_static"):
                return ["resolve_receiver_obstacle", "leave_message"]
            return ["activate_or_bind_receiver", "leave_message"]
        if adapter in {"requires_activation", "requires_receiver_binding"}:
            return ["activate_or_bind_receiver", "leave_message"]
        if adapter == "readiness_incomplete":
            return ["refresh_preflight", "leave_message"]
    if observation.get("host_state") == "unknown":
        if observation.get("observation_request") == "requested":
            return ["check_pending_preflight_later", "leave_message"]
        return ["refresh_preflight", "leave_message"]
    return []


def with_availability_options(observation):
    options = availability_options(observation)
    return {**observation, **({"next_options": options} if options else {})}


def observe(root, actor, target, carrier, *, explicit=False, actor_source=None, exclude_id=None):
    if target is None:
        return contact.cached(root, None)
    try:
        prior = contact.prior_contact_hint(root, actor, target, actor_source=actor_source,
                                           exclude_id=exclude_id, persist_throttle=not explicit)
    except (OSError, ValueError, sqlite3.Error):
        # Incomplete or unavailable local history cannot block delivery or certify a previous letter.
        prior = None
    history = {"prior_correspondence": prior} if prior else {}
    if carrier == "local" and target.get("client") == "claude":
        # P2 (6): before any route is committed, per route: usable now, learned state, what would be set up here.
        from src.adapters import claude_pipe_route
        history["routes"] = claude_pipe_route.foresight(root, target["session"], target.get("claude_home"),
                                                        describe=True)
        from src.adapters import claude_send_modes  # P4 (1): which route each delivery choice would take
        plan = claude_send_modes.plan(history["routes"])
        if plan:
            history["route_plan"] = plan
    observed = contact.cached(root, target, actor=actor)
    if not explicit and not observed["host_observation_stale"]:
        return with_availability_options({**observed, **history, "transport": carrier, "live_check": "cached"})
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
    return with_availability_options({**observed, **receipt, **history, "transport": carrier})


def _local_status_readonly(root, payload, *, expected_target=None):
    """Inspect local recipient mailbox status on a read-only connection without BEGIN IMMEDIATE."""
    from src.runtime import mail_lifecycle
    op, ident = mail_lifecycle._params(payload)
    actor = messages.normalize_participant(payload.get("actor"))
    devices = transport.directory(root)
    denied = {"ok": False, "id": ident, "status": "unavailable"}
    if op != "status" or not actor or not devices.same(actor["device"], devices.node):
        return denied
    if not (root / "state" / "messages.sqlite3").is_file():
        return denied
    with messages._database(root, write=False) as db:
        row = messages._stored_message(db, ident)
        author, receiver = mail_lifecycle._participants(row, root)
        if not author or not receiver or not devices.same(receiver["device"], devices.node):
            return denied
        if expected_target is not None and not messages.matches_participant(
                receiver, messages.normalize_participant(expected_target), exact=True, root=root):
            return denied
        is_author = messages.matches_participant(actor, author, exact=True, root=root)
        is_receiver = messages.matches_participant(actor, receiver, exact=True, root=root)
        if not (is_author or is_receiver):
            return denied
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        work = (db.execute("SELECT * FROM mail_observations WHERE id=?", (row["id"],)).fetchone()
                if "mail_observations" in tables else None)
        links = (db.execute("SELECT revision,operation,at FROM mail_revisions WHERE original=? ORDER BY rowid",
                            (row["id"],)).fetchall()
                 if "mail_revisions" in tables else [])
        parent = (db.execute("SELECT original,operation,at FROM mail_revisions WHERE revision=?",
                             (row["id"],)).fetchone()
                  if "mail_revisions" in tables else None)
        read_scope = None
        if row["read_at"]:
            if row["read_by_endpoint"] is None:
                read_scope = "device"
            else:
                import json
                try:
                    reader = messages.normalize_participant(json.loads(row["read_by_endpoint"]))
                except (TypeError, ValueError):
                    reader = None
                if messages.matches_participant(reader, receiver, exact=True, root=root):
                    read_scope = "session"
        current = {
            "ok": True, "status": "observed", "id": row["id"], "scope": "recipient_mailbox",
            "read_scope": read_scope,
            "received_at": row["received_at"], "read_at": row["read_at"], "withdrawn_at": row["withdrawn_at"],
            "replacement_id": row["replacement_id"], "version": work["version"] if work else 0,
            "communication_intent": row["communication_intent"],
            "work_state": work["work"] if work else None, "work_at": work["work_at"] if work else None,
            "reply_intent": work["intent"] if work else None,
            "reply_intent_at": work["intent_at"] if work else None,
            "reason": work["reason"] if work else None, "revisions": [dict(r) for r in links],
            "revision_of": dict(parent) if parent else None,
        }
        if receiver.get("client") == "claude":
            # P1 (5b): local-only fact for honest wake wording (never sent to a remote sender's strict schema).
            from src.adapters import claude_hook_state
            notice = claude_hook_state.notice_view(db, receiver["session"], row["seq"])
            if notice is not None:
                from src.runtime import wake_source  # R06 (refute1 B1): the chat's own reply time, this device's clock
                replied = wake_source.reply_time(root, row["id"], receiver)
                if replied:
                    notice["replied_at"] = replied
                current["hook_notice"] = notice
        from src.runtime import reception_consent  # P3: local only; reception this letter's delivery set up
        setup = reception_consent.for_letter(root, row["id"])
        if setup:
            current["reception_setup"] = setup
        if payload.get("operation_id") == mail_lifecycle.HOST_PLACEMENT_QUERY:
            from src.adapters import mail_arrival
            from src.runtime import wake_recovery
            placement = wake_recovery.observation(root, ident).get("placement")
            if placement is None:
                try:
                    if mail_arrival.host_accepted(root, row["seq"], ident, row["received_at"]):
                        placement = "original_session"
                except (OSError, ValueError, sqlite3.Error):
                    pass  # optional hint; a busy github-mail ledger must not fail status (R9C-3)
            if placement in {"current_turn", "original_session", "next_turn"}:
                current["host_placement"] = placement
        return current


def remote_or_local(root, carrier, payload):
    target = payload["target"]
    if carrier == "local":
        body = {k: v for k, v in payload.items() if k != "target"}
        if body.get("op") == "status":
            return _local_status_readonly(root, body, expected_target=target)
        from src.runtime import mail_lifecycle
        return mail_lifecycle.apply(root, body, expected_target=target)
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
    chosen_route = None
    best = -1
    for route in routes:
        result = remote_or_local(root, route, command)
        checks.append({"transport": route, "status": result.get("status", "unknown")})
        snapshot = result.get("evidence") or result
        rank = int(result.get("status") == "requested")
        if (snapshot.get("ok") is True and snapshot.get("scope") == "recipient_mailbox"
                and snapshot.get("id") == command["id"]):
            if snapshot.get("withdrawn_at") or (snapshot.get("read_at") and snapshot.get("read_scope") == "session"):
                chosen, chosen_route = result, route  # final; P4 (5) may still add the wake report below
                break
            rank = {"original_session": 5, "current_turn": 5, "next_turn": 4}.get(snapshot.get("host_placement"),
                    3 if snapshot.get("read_at") else 2)
        if rank > best:
            chosen, chosen_route, best = result, route, rank
    failed = {c["transport"] for c in checks if c["status"] in {"unconfirmed", "unavailable", "control_unavailable"}}
    wake_route = chosen_route if chosen_route in ("ssh", "direct") else None
    if wake_route is None and automatic:
        # R06 (O3): the route order must not change the conclusion. When the strongest answer came from a route
        # that does not carry the receiver's wake report, one bounded, read-only query for this same ID goes to an
        # authorised synchronous route of this exchange (never a resend). Without one, the read stays, cause unknown.
        wake_route = next((r for r in routes if r in ("ssh", "direct") and r not in failed), None)
    if wake_route and (command.get("target") or {}).get("client") == "claude":
        # P4 (5): one extra query for the receiver's wake report; an older receiver answers without it.
        from src.runtime import wake_source
        try:
            chosen = _merge_wake_report(chosen, remote_or_local(root, wake_route, wake_source.sender_query(command)),
                                        command["id"])
        except Exception:
            pass
    return chosen, checks


def _snapshot(result):
    result = result if isinstance(result, dict) else {}
    return result.get("evidence") if isinstance(result.get("evidence"), dict) else result


def _same_letter(result, identifier):
    snap = _snapshot(result)
    return snap.get("ok") is True and snap.get("scope") == "recipient_mailbox" and snap.get("id") == identifier


def _merge_wake_report(chosen, extra, identifier):
    """R06 (V05): combine the first status answer with the wake-report answer for the same letter.

    The second answer must be this letter's own mailbox snapshot (same ID); another letter's evidence is never
    copied. It is the newer complete snapshot, so its read and withdrawal facts are kept as a whole (a read the
    first answer did not have yet must not be dropped while its reminder is copied). Irreversible facts only the
    first answer had are kept too. Contradicting arrival times leave the first answer without a wake report."""
    from src.runtime import wake_source
    if not _same_letter(extra, identifier):
        return chosen
    snap = _snapshot(extra)
    newer = {k: v for k, v in snap.items() if k != "wake_source"}
    if _same_letter(chosen, identifier):
        base = _snapshot(chosen)
        if base.get("received_at") and newer.get("received_at") and base["received_at"] != newer["received_at"]:
            return chosen
        for key in ("host_placement", "withdrawn_at", "replacement_id"):
            if base.get(key) and not newer.get(key):
                newer[key] = base[key]
        if base.get("read_at") and not newer.get("read_at"):
            newer["read_at"], newer["read_scope"] = base["read_at"], base.get("read_scope")
    try:
        merged = wake_source.merge(newer, extra, identifier)  # Codex (INTERFACES 10:46): checks the same ID too
    except TypeError:
        merged = wake_source.merge(newer, extra)
    if isinstance(chosen, dict) and isinstance(chosen.get("evidence"), dict):
        return {**chosen, "evidence": merged}
    return merged


def _waited_reply(message, identifier):
    """R06 (AG-05 5A): the reply a --wait-reply wait returned, in related_reply's shape, or None. Only a substantive
    reply (kind reply) to this exact letter counts, as for msg status; the wait itself filtered its exact sender."""
    if (isinstance(message, dict) and message.get("reply_to") == identifier and message.get("kind") == "reply"
            and not message.get("withdrawn_at") and message.get("id")):
        return {key: message[key] for key in ("id", "reply_to", "received_at") if message.get(key)} | {
            "source": "reply_wait"}
    return None


def _first_reply(root, identifier, actor, target):
    """R06 (V09/O2): the earliest substantive reply to this letter from its exact recipient to its exact author, as
    {id, received_at}, or None. The latest reply is shown; the first one bounds when the chat took the letter up."""
    import json
    from contextlib import closing
    path = root / "state" / "messages.sqlite3"
    if not identifier or not actor or not target or not path.is_file():
        return None
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
            cols = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
            if not {"sender_endpoint", "recipient_identity", "received_at"} <= cols:
                return None
            present = " AND withdrawn_at IS NULL" if "withdrawn_at" in cols else ""
            for mid, recv, sender, destination in db.execute(
                    "SELECT id,received_at,sender_endpoint,recipient_identity FROM messages WHERE reply_to=? AND "
                    "kind='reply'" + present + " ORDER BY seq ASC", (identifier,)):
                if (messages.matches_participant(json.loads(sender or "null"), target, root=root, exact=True)
                        and messages.matches_participant(json.loads(destination or "null"), actor, root=root,
                                                         exact=True)):
                    return {"id": mid, "received_at": recv}
    except (sqlite3.Error, ValueError, TypeError, OSError):
        return None
    return None


def delivery_view(root, identifier, actor, target, submission, previous, recipient_result=None, *, addressed=True,
                  linked_reply=None):
    from src.runtime.delivery_status import summarize
    observation = recipient_result or {}
    linked = contact.related_reply(root, identifier, actor, target) or _waited_reply(linked_reply, identifier)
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
    first = None
    if record.get("reply"):
        # Codex (INTERFACES 10:37/10:46): related_reply may carry the first reply itself; otherwise look it up.
        if linked.get("first_received_at"):
            first = {"received_at": linked["first_received_at"], **({"id": linked["first_id"]}
                                                                     if linked.get("first_id") else {})}
        else:
            first = _first_reply(root, identifier, actor, target)
    if first and first.get("received_at") and first["received_at"] != record["reply"].get("received_at"):
        record["first_reply"] = first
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
        record["reply"] = {key: linked[key] for key in ("id", "received_at", "source", "first_id", "first_received_at")
                           if linked.get(key)}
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
        observation = observe(root, actor, target, carrier, explicit=True, actor_source=source)
        if args.client != target["client"]:
            observation["probed_client"] = target["client"]
            observation["selected_adapter_readiness"] = "unverified"
            if observation.get("next_options") in (
                ["use_supported_delivery_mode"],
                ["inspect_exact_receiver_setup", "leave_message"],
                ["resolve_receiver_obstacle", "leave_message"],
                ["activate_or_bind_receiver", "leave_message"],
                ["refresh_preflight", "leave_message"],
            ):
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
            own = _local_status_readonly(root, {"op": "status", "actor": actor, "id": args.id})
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
        if args.action in {"recall", "replace", "correct"} and target and actor:
            snapshot = recipient_result.get("evidence") or recipient_result
            if snapshot.get("scope") == "recipient_mailbox":
                contact.confirmed_delivery(root, args.id, actor, target, snapshot, None)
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
            from src.runtime import wake_recovery, wake_worker
            sched = wake_recovery.schedule(root, args.id, route="local") or {"state": "not_found"}
            if sched.get("state") == "parked_static" and wake_recovery.inspect_parked_readiness(root, args.id, route="local"):
                sched = {**sched, "rearm_ready": True}
                wake_worker.dispatch_rearm_detached(root)
            previous["recipient_wake"] = sched
        declared = contact.declaration(root, actor, target) if actor else None
        if declared:
            previous["recipient_declaration"] = declared
    # review.11: same-device facts by this letter's ID: xdev's own wake notices about it (N1; msg inbox hides the
    # no-action ones) and its late-reply row (B1: delivered / not_submitted / unknown, as the ledger records it).
    notices = messages.machine_notices(root, args.id)
    if notices:
        previous["xdev_notices"] = notices
    from src.runtime import late_reply
    late = late_reply.for_letter(root, args.id)
    if late:
        previous["late_reply"] = late
    return {**previous, "query_status": previous["status"], "status": delivery["state"], "delivery": delivery,
            "dispatch": details, "recipient_observation": recipient_result, "recipient_checks": checks,
            "linked_reply": linked, "reply_evidence": "linked_reply_received" if linked else "unverified",
            "queried_at": contact.now(), **({"next_options": choices} if choices else {})}



_CONFIRMED = {
    "submitted": "Carrier accepted the letter; recipient mailbox delivery is unconfirmed.",
    "pending_wake": "Recipient mailbox has the letter; the addressed chat's read is unconfirmed.",
    "queued": "Host queued the notice for a later turn; the addressed chat's read is unconfirmed.",
    # R06 (AG-04): a host's acceptance does not show that the chat took the note up.
    "accepted": ("The recipient's host accepted xdev's note for the original chat; whether the chat took it up, "
                 "read the letter or worked on it is unconfirmed."),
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
    example = "If delayed delivery is acceptable, use --queue for this letter. --return-queue applies to replies back to you."
    if reply_to and reply_id:
        return {"argument_example": example,
                "next_action": message + " If delayed delivery is acceptable, use retry_args_prefix with the original text. Replace the previous delivery mode and keep the other options.",
                "retry_args_prefix": ["msg", "reply", reply_to, "--queue", "--id", reply_id]}
    return {"argument_example": example, "next_action": message + " If delayed delivery is acceptable, retry this letter with --queue and the same ID."}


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
STOPPED_WAKE_NEXT = ("This letter is in the recipient mailbox, and automatic wake polling is stopped for this route. "
                     "Resolve the reported receiver obstacle or have the addressed chat read directly from its inbox.")
ON_NEXT_START_WAKE_NEXT = ("This letter is in the recipient mailbox, and its reminder is recorded for the chat's next "
                           "SessionStart. Reopen or resume the addressed chat so the queued reminder fires.")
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
    static_flag = recovery.get("static") is True
    parked_flag = recovery.get("parked") is True
    hook_backlog_flag = recovery.get("hook_backlog") is True
    ledger_unverified = recovery.get("status") == "unverified"
    row = result.get("recipient_wake") or {}
    current = row.get("state")
    retry = {"scheduled": scheduled, "as_of": as_of}
    if hook_backlog_flag:
        retry["hook_backlog"] = True
    if ledger_unverified or current == "unverified":
        retry["ledger_unavailable"] = True
    if scheduled is not None:
        retry["reported_at"] = attempt.get("observed_at") or observed_at
        if recovery.get("worker"):
            retry["worker_at_report"] = recovery["worker"]
    if current in {"parked_static", "notice_due"} or static_flag:
        retry["state"] = "parked_static"
        retry["static"] = True
        retry["parked"] = bool(current in {"parked_static", "notice_due"} or parked_flag)
        s_reason = row.get("static_reason") or recovery.get("static_reason")
        if s_reason:
            retry["static_reason"] = s_reason
        if row.get("rearm_ready") is True:
            retry["rearm_ready"] = True
        return retry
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


def _wake_action(route, retry, intent):
    """Describe the disposition of this wake attempt without authorizing a repeat."""
    from src.runtime import wake_recovery
    state = retry["state"]
    stop = retry.get("stop_code")
    hook_wait = route.get("error_code") in {"CLAUDE_HOOK_ENGINE_EXITED", "CLAUDE_HOOK_NOT_STARTED"}
    if state == "window_ended" and not hook_wait:
        return {"state": "stopped", "reason": "recovery_window_ended"}
    if retry.get("ledger_unavailable") is True and not hook_wait:
        return {"state": "stopped", "reason": "wake_ledger_unavailable"}
    if state == "stopped" and stop in {"no_live_letter", "no_recovery_requested", "address_unverified",
                                       "already_read", "unverified_reply_origin", "recipient_reported",
                                       "authorization_revoked", "expired"}:
        return {"state": "stopped", "reason": stop}
    if state == "attempt_claimed" or stop == "wake_accepted":
        return {"state": "check_same_id", "reason": "host_attempt_recorded", "resend": False}
    static_reason = (route.get("static_reason")
                     or wake_recovery.static_wake_reason(route)
                     or retry.get("static_reason"))
    if static_reason or state == "parked_static":
        return {"state": "stopped", "reason": static_reason or "static_unreachable", "static": True}
    if route.get("error_code") in {"CLAUDE_HOOK_ENGINE_EXITED", "CLAUDE_HOOK_NOT_STARTED"}:
        r_code = "engine_exited" if route.get("error_code") == "CLAUDE_HOOK_ENGINE_EXITED" else "hook_not_started"
        bg_sched = bool(state == "pending" or (state == "not_observed" and retry.get("scheduled") is True))
        out = {"state": "on_next_start", "reason": r_code, "resend": False}
        if bg_sched:
            if retry.get("worker_at_report") in {"start_failed", "unconfirmed"}:
                out["worker_unconfirmed"] = True
            else:
                out["background_recovery_scheduled"] = True
        return out
    if state == "pending" or (state == "not_observed" and retry.get("scheduled") is True):
        # A remote schedule is dated at reported_at. A later local observation takes precedence.
        source = "recipient_retry_row" if state == "pending" else "send_time_report"
        if retry.get("worker_at_report") in {"start_failed", "unconfirmed"}:
            return {"state": "recovery_scheduled", "reason": "worker_unconfirmed", "source": source}
        return {"state": "recovery_scheduled", "reason": "recipient_retry_recorded", "source": source}
    if route.get("outcome") == "refused_before_write":
        if intent in {"inform", "invite"} and (route.get("transport") == "local" or state == "not_scheduled"):
            return {"state": "stopped", "reason": "no_recovery_requested"}
        if state == "not_scheduled":
            return {"state": "stopped", "reason": "retry_not_scheduled"}
    if route.get("outcome") == "stopped_before_write":
        return {"state": "stopped", "reason": route.get("error_code") or route["status"]}
    if route.get("error_code") == "CLAUDE_HOOK_SIGNAL_WRITTEN":
        from src.adapters.claude_hook_state import LISTENER_STATES
        listener = route.get("listener_state") if route.get("listener_state") in LISTENER_STATES else "listener_unverified"
        reason = "hook_signal_written" if listener in {"live", "watch_expected"} else listener
        return {"state": "check_same_id", "reason": reason, "listener_state": listener, "resend": False}
    # Missing or historical carrier evidence cannot prove a terminal rejection on another device.
    return {"state": "check_same_id", "reason": "host_result_unconfirmed", "resend": False}


def _compute_wake_outcome(state, submission, pending_info=None, *, unsent_reason=None, observation=None, as_of=None,
                          reply=None):
    """Tri-state wake verdict; Claude file-hook letters are refined by how the hook actually announced them (P1 5b).
    R06 (refute4 X2): as_of and the linked reply's record bound how long an admission took to be taken up."""
    from src.adapters import claude_hook_state
    outcome = _stored_wake_outcome(state, submission, pending_info, unsent_reason=unsent_reason)
    outcome = claude_hook_state.refine_outcome(outcome, state, submission, observation=observation, as_of=as_of)
    from src.runtime import wake_source  # P4 (5): woken=true needs the receiver's reported source and time
    outcome = wake_source.honest(outcome, state, submission, observation=observation, as_of=as_of, reply=reply)
    return wake_source.listener_passthrough(outcome, state, submission)


def _stored_wake_outcome(state, submission, pending_info=None, *, unsent_reason=None):
    """Machine-readable tri-state wake verdict strictly derived from actual stored state (Decision 2.1 & 2.2)."""
    if state in {"accepted", "queued", "read", "replied"}:
        if state in {"read", "replied"} or submission.get("session_status") == "already_read":
            return {"woken": True, "retry": "none", "reason": "already_read"}
        if state == "queued":
            # The host placed the notice for a later turn; that turn has not been observed.
            return {"woken": "unconfirmed", "retry": "none", "reason": "queued_next_turn"}
        return {"woken": True, "retry": "none", "reason": "admitted"}
    if state == "withdrawn":
        return {"woken": False, "retry": "none", "reason": "withdrawn"}
    if unsent_reason is not None:
        return {"woken": False, "retry": "none", "reason": unsent_reason}
    if state != "pending_wake" or pending_info is None:
        return {"woken": "unconfirmed" if state in {"submitted", "unknown"} else False,
                "retry": "none", "reason": state}
    route = pending_info["native_route"]
    retry = pending_info["wake_retry"]
    action = pending_info["wake_action"]
    attempt = submission.get("native_attempt") or {}
    err_code = route.get("error_code") or attempt.get("error_code") or submission.get("error_code")
    if err_code == "CLAUDE_HOOK_SIGNAL_WRITTEN":
        from src.adapters.claude_hook_state import LISTENER_STATES
        listener = (route.get("listener_state")
                    or attempt.get("listener_state")
                    or (submission.get("session_notification") or {}).get("listener_state"))
        if listener not in LISTENER_STATES:
            listener = "listener_unverified"
        if listener in ("live", "watch_expected"):
            # review.11 (I2): the watching chat's hook usually announces within seconds; check the same ID. Reopening
            # the chat (its next start) is only the fallback when no route consumes the signal.
            return {"woken": "unconfirmed", "retry": "check_same_id", "fallback": "on_next_start",
                    "reason": "hook_signal_written", "listener_state": listener}
        return {"woken": "unconfirmed", "retry": "on_next_start",
                "reason": "hook_signal_written", "listener_state": listener}
    if action.get("state") == "on_next_start":
        return {"woken": False, "retry": "on_next_start", "reason": action["reason"]}
    if retry.get("ledger_unavailable") is True or action.get("reason") == "wake_ledger_unavailable":
        return {"woken": False, "retry": "none", "reason": "wake_ledger_unavailable"}
    if action.get("static"):
        # Master Rule (Decision 2.1 & 2.2 rows 6, 7a, 7b, 8): retry='on_receiver_change' ONLY when parked:True!
        actually_parked = retry.get("parked") is True
        out = {"woken": False, "retry": "on_receiver_change" if actually_parked else "none", "reason": action["reason"]}
        if retry.get("rearm_ready") is True:
            out["rearm_ready"] = True
        return out
    if action["state"] == "recovery_scheduled":
        reason = route.get("diagnostic_code") or err_code or action["reason"]
        return {"woken": False, "retry": "scheduled", "reason": reason}
    if action["state"] == "stopped":
        woken = ("unconfirmed"
                 if action["reason"] == "recovery_window_ended" and route.get("outcome") in {"unknown", "unconfirmed", None}
                 else False)
        reason = route.get("diagnostic_code") or action["reason"]
        return {"woken": woken, "retry": "none", "reason": reason}
    return {"woken": "unconfirmed", "retry": "none", "reason": action["reason"]}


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
                                               "diagnostic_code", "listener_state", "wait_hook", "host_version",
                                               "static_reason", "outcome", "observed_at") if key in attempt}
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
    retry = _wake_retry(result, submission, attempt, received, as_of, observed_at)
    intent = result.get("communication_intent") or dispatch.get("intent")
    return {"inbox": inbox, "native_route": route, "wake_retry": retry,
            "wake_action": _wake_action(route, retry, intent), "last_check": last}


def _local_hook_route(target):
    """P1 (5b): a same-device Claude target whose profile has the xdev file hook (read-only), else None."""
    if not isinstance(target, dict) or target.get("client") != "claude" or not target.get("session"):
        return None
    try:
        root = transport.home()
        if not transport.directory(root).same(target.get("device"), transport.node(root)):
            return None
        from src.adapters import claude_hook_state
        return claude_hook_state.hook_route(root, target["session"], target.get("claude_home"))
    except Exception:
        return None


def _claude_reach_facts(target, attempt, outcome=None):
    """R06: (hook, wait_hook) for a Claude letter that has not reached the chat, read-only and best effort.

    hook is 'set_up' when xdev's file hook is known to be set up for the chat's profile: this send set it up under
    the install consent (native_attempt.reception_setup), the receiver's ledger already shows a hook route reminding
    the chat of this letter, the chat already has a ready hook slot, or (same device) the chat's Claude home is
    enrolled. Otherwise None (not set up, or not knowable from here). A discovered home path is never returned: the
    sender's text names only the profile the address itself carries."""
    attempt = attempt if isinstance(attempt, dict) else {}
    wait = attempt.get("wait_hook")
    setup = attempt.get("reception_setup") if isinstance(attempt.get("reception_setup"), dict) else {}
    if (setup.get("state") in ("applied", "already_met")
            and (setup.get("requirements") or {}).get("claude.file_hook") == "met"):
        return "set_up", wait
    route = (outcome or {}).get("wake_route") if isinstance(outcome, dict) else None
    if route in ("wait-hook", "file-changed", "cwd-backlog", "startup-backlog"):
        return "set_up", wait or ("installed" if route == "wait-hook" else None)
    route = _local_hook_route(target)
    if route:
        return "set_up", wait or route.get("wait_hook")
    try:
        root = transport.home()
        if transport.directory(root).same(target.get("device"), transport.node(root)):
            from src.adapters import claude_hook_state, claude_reception
            found = claude_reception.target_home(root, target["session"], target.get("claude_home"))
            if found and found[1] == "enrolled":
                return "set_up", wait or ("installed" if claude_hook_state.wait_hook_installed(found[0])
                                          else "not_installed")
    except Exception:
        pass
    return None, wait


def _physical_client(target, client):
    """R06 (V08): the recipient's own client decides which alternatives apply; a delivery name such as
    claude-channel is a route to the same Claude chat."""
    physical = (target or {}).get("client") if isinstance(target, dict) else None
    name = physical or client
    try:
        from src.adapters import sessions  # Antigravity (INTERFACES 10:44): sessions.physical_client, when present
        if hasattr(sessions, "physical_client") and isinstance(name, str):
            name = sessions.physical_client(name) or name
    except Exception:
        pass
    if isinstance(name, str) and name.startswith("claude-") and name.endswith("channel"):
        return "claude"
    return name


def _younger_than_take_up(at, as_of):
    """True only when 'at' is a valid time on this sender's clock within TAKE_UP_SECONDS of this check."""
    from src.adapters import claude_hook_state
    then, now = contact._timestamp(at), contact._timestamp(as_of or contact.now())
    return bool(then and now and 0 <= (now - then).total_seconds() <= claude_hook_state.TAKE_UP_SECONDS)


def _claude_unreached(target, client, outcome, as_of=None, submission=None):
    """R06: a Claude letter the chat cannot be shown now (no live registration, offline, hook not installed or not
    started yet, consent refused, config dir not found, not consuming, unverified host version, later or unread
    reminder, a pipe note still unverified and unread after TAKE_UP_SECONDS, refute2 N1: a note admitted to the
    original session but not taken up in that window). A chat whose watch is in place (seconds), whose pipe note or
    admission is younger than that window, or that was woken is excluded.

    V08: the physical recipient decides (claude-channel is Claude too). A written hook signal counts as 'in place'
    only while its recorded time is younger than that window; a record without a time is not."""
    if _physical_client(target, client) != "claude" or not isinstance(outcome, dict):
        return False
    from src.adapters import claude_hook_state
    if outcome.get("woken") is True or claude_hook_state.pipe_note_fresh(outcome):
        return False
    if outcome.get("reason") == "admitted_placement_unverified":
        # Both times are the sender's own clock (the attempt's observed time and this check's time).
        if _younger_than_take_up(outcome.get("admitted_at"), as_of):
            return False
    if outcome.get("reason") == "hook_signal_written" and outcome.get("retry") == "check_same_id":
        attempt = (submission or {}).get("native_attempt") if isinstance(submission, dict) else None
        return not _younger_than_take_up((attempt or {}).get("observed_at"), as_of)
    return True


def _mailbox_alternatives(client, session, identifier, *, profile=None, status_args=None, error=None):
    """R06 (AG-06 6D, C3): workable ways for a non-Claude chat this letter has not reached: the chat (or its user)
    reads its own mailbox, the sender keeps checking the same ID, and for an inactive Antigravity sidecar the
    receiving device re-notifies the same letter once the sidecar is on. Argument lists only; commands exist here."""
    from src.adapters import claude_hook_state
    if not client or not session or not identifier:
        return [], ""
    as_profile = ["--as-profile", profile] if profile else []
    inbox = ["msg", "inbox", "--as-client", client, "--as-session", session, *as_profile, "--unread-only"]
    read = ["msg", "read", identifier, "--as-client", client, "--as-session", session, *as_profile]
    status = list(status_args) if status_args else ["msg", "status", identifier]
    options = [{"option": "chat_reads_mailbox", "run_by": "addressed_chat_or_its_user", "args": inbox,
                "then_args": read}]
    parts = [f"Ask the chat, or its user, to read its mailbox: {claude_hook_state._cmd(inbox)}, then "
             f"{claude_hook_state._cmd(read)}."]
    if client == "antigravity" and error in {"ANTIGRAVITY_SIDECAR_NOT_ACTIVE", "ANTIGRAVITY_BINDING_UNVERIFIED"}:
        renotify = ["ai", identifier, "--client", "antigravity", "--session", session, "--queue"]
        options.append({"option": "renotify_after_sidecar", "run_on": "receiving_device", "args": renotify})
        parts.append(f"After the Antigravity sidecar is on, {claude_hook_state._cmd(renotify)} on the receiving "
                     "device notifies the chat of this same letter (no resend).")
    options.append({"option": "keep_checking_same_id", "args": status})
    parts.append(f"The letter stays in the recipient mailbox; keep checking this ID with "
                 f"{claude_hook_state._cmd(status)} instead of resending.")
    return options, "Other ways to reach this chat: " + " ".join(parts)


def _add_alternatives(result, guidance, options, text):
    if not options:
        return
    guidance["alternatives"] = options
    guidance["next"] = ((guidance.get("next") or PENDING_WAKE_NEXT) + " " + text).strip()
    if "next_action" in result:
        result["next_action"] = guidance["next"]


def _enable_hook_cmd(profile):
    from src.adapters import claude_hook_state
    return claude_hook_state._cmd(["ai", "--enable-claude-hook", "--claude-home", profile or "<profile>"])


def _verdict_observation(result, identifier):
    """R06 (V09): the live snapshot of this letter when the latest check returned one, else the retained record
    (the same exchange's earlier confirmed arrival and read), so a failed probe does not turn a timely read late."""
    raw = result.get("recipient_observation")
    record = (result.get("delivery") or {}).get("record") or {}
    if _same_letter(raw, identifier):
        # Codex (INTERFACES 10:37): the exact ID with the merged, confirmed session read; never a device read.
        snap = dict(_snapshot(raw))
        # A mailbox row's read is written once: a live device-scope read stays device-scope (never upgraded).
        if record.get("read_at") and not snap.get("read_at"):
            snap.update(read_at=record["read_at"], read_scope="session")
        if record.get("received_at") and not snap.get("received_at"):
            snap["received_at"] = record["received_at"]
        return snap
    if not record.get("received_at"):
        return raw
    kept = {"ok": True, "status": "observed", "scope": "recipient_mailbox", "id": identifier,
            "received_at": record["received_at"], "source": "retained_record"}
    if record.get("read_at"):
        kept.update(read_at=record["read_at"], read_scope="session")
    if record.get("withdrawn_at"):
        kept["withdrawn_at"] = record["withdrawn_at"]
    return kept


def _mark_unverified_placement(outcome, client):
    """R06 (AG-04 4C): a client whose contract never verifies placement (Antigravity) keeps that mark when its
    admission reached the sender only later (recovery, a carrier report or a status query)."""
    if not isinstance(outcome, dict) or outcome.get("woken") is True or outcome.get("placement"):
        return outcome
    if outcome.get("reason") not in {"admission_time_unreported", "admitted_not_taken_up", "admitted_read_late",
                                     "admitted_take_up_unreported", "read_wake_source_unverified"}:
        return outcome
    try:
        from src.adapters import sessions
        if client and sessions.descriptor(client).get("busy_placement") == "unverified":
            return {**outcome, "placement": "unverified"}
    except Exception:
        pass
    return outcome


def _guide_letter(result, args, *, group_preflight_rejected=False, group_copy=False):
    current = result.pop(REPLAY_DECLARATION, None)
    state = (result.get("delivery") or {}).get("state")
    identifier = result.get("id")
    if state not in _CONFIRMED or not identifier or result.get("scope") == "recipient_mailbox":
        return
    dispatch = result.get("dispatch") or {}
    # Codex (INTERFACES 10:56): a submission fetched by this letter's ID carries that ID (an explicit other ID in
    # the stored record is kept, so the judgement can reject it).
    submission = {"id": identifier, **dispatch["submission"]} if dispatch.get("submission") else result
    target = result.get("recipient_identity") or dispatch.get("recipient")
    intent = result.get("communication_intent") or dispatch.get("intent") or getattr(args, "intent", None)
    guidance = {"confirmed": _CONFIRMED[state]}
    result["follow_up"] = guidance
    record = (result.get("delivery") or {}).get("record") or {}
    if state in {"read", "replied"} and record.get("read_at"):
        guidance["read"] = {"at": record["read_at"], "scope": "session"}
    if state == "replied" and record.get("reply"):
        guidance["reply"] = record["reply"]
    # P1 (5b): the recipient-side facts and the query time let a hook letter's verdict name its real route.
    # R06 (V09): a failed latest probe falls back to the retained record; the first reply bounds take-up time.
    seen = {"observation": _verdict_observation(result, identifier), "as_of": result.get("queried_at"),
            "reply": record.get("first_reply") or record.get("reply")}
    delivery_client = submission.get("client") or result.get("client") or (target or {}).get("client")
    physical = _physical_client(target, delivery_client)

    def outcome_for(name, *args, **extra):
        return _mark_unverified_placement(_compute_wake_outcome(name, submission, *args, **{**seen, **extra}),
                                          physical)

    if state in {"replied", "withdrawn", "mailbox_received"}:
        if target and state in {"replied", "withdrawn"}:
            result["recipient_wake_outcome"] = outcome_for(state)
        elif target and state == "mailbox_received":
            # R06 (AG-05 5B): a letter without a session notice of its own (a late reply to a --wait-reply wait)
            # still reports how the receiver announced it, by the same ID and recipient, or that it is unverified.
            outcome = outcome_for("pending_wake")
            if outcome.get("reason") == "pending_wake" and outcome.get("woken") is not True:
                outcome = {"woken": "unconfirmed", "retry": "check_same_id", "reason": "mailbox_wake_unverified"}
            result["recipient_wake_outcome"] = outcome
        return
    if target and state in {"accepted", "queued", "read", "submitted", "unknown"}:
        result["recipient_wake_outcome"] = outcome_for(state)
    observed = result.get("recipient_observation") or {}
    observed = observed.get("evidence") or observed
    if (observed.get("ok") is not True or observed.get("id") != identifier
            or observed.get("scope") != "recipient_mailbox"):
        observed = {}
    work, reply = observed.get("work_state"), observed.get("reply_intent")
    if work or reply:
        guidance["recipient_report"] = {k: observed[k] for k in ("work_state", "reply_intent") if observed.get(k)}
    if work == "blocked" or reply == "no_reply" or (work == "completed" and reply != "will_reply"):
        if target and state == "pending_wake":
            # R06 (AG-06 6B): the recipient's report ends the guidance, not the wake verdict.
            result["recipient_wake_outcome"] = outcome_for(state, _pending_view(result, submission, dispatch))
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
        probe = ["msg", "preflight", "--to", target["device"], "--client", delivery_client,
                 "--session", target["session"], *explicit_actor]
        profile = target.get("codex_home") or target.get("claude_home")
        if profile:
            probe.extend(["--profile", profile])
        guidance["check_receiver_args"] = probe
    if unsent:
        guidance["confirmed"] = "This attempt stopped before mailbox submission."
        guidance["reason"] = contact._code(error, upper=True) or contact._code(submission.get("status")) or "not_submitted"
        if target:
            result["recipient_wake_outcome"] = outcome_for(state, unsent_reason=guidance["reason"])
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
    from src.adapters import claude_hook_state

    def claude_options(outcome, *, prefix=""):
        """R06 (AG-06 6A, C3): the Claude alternatives for any state this letter has not reached the chat in."""
        if not target or physical != "claude" or not _claude_unreached(target, delivery_client, outcome,
                                                                       as_of=result.get("queried_at"),
                                                                       submission=submission):
            return
        reach_hook, reach_wait = _claude_reach_facts(target, submission.get("native_attempt"), outcome)
        options, extra_txt = claude_hook_state.claude_alternatives(
            target["session"], identifier, claude_home=target.get("claude_home"), status_args=status_args,
            hook=reach_hook, wait_hook=reach_wait)
        _add_alternatives(result, guidance, options, prefix + extra_txt)

    def mailbox_options(outcome):
        """R06 (AG-06 6D): a non-Claude chat this letter is in the mailbox of but has not reached."""
        if not target or physical == "claude" or not isinstance(outcome, dict) or outcome.get("woken") is True:
            return
        attempt = submission.get("native_attempt") if isinstance(submission.get("native_attempt"), dict) else {}
        options, text = _mailbox_alternatives(
            physical, target.get("session"), identifier, profile=target.get("codex_home") or target.get("claude_home"),
            status_args=status_args, error=attempt.get("error_code") or submission.get("error_code"))
        if options:
            # The next step stays as it was; the alternatives are listed beside it (argument lists and one note).
            guidance["alternatives"] = options
            guidance["alternatives_note"] = text

    if state == "failed":
        if target:
            result["recipient_wake_outcome"] = outcome_for(state)
        guidance["next"] = ("Check this ID before retrying. If no copy was submitted, resolve the reported "
                            "cause and reuse this ID.")
        claude_options(result.get("recipient_wake_outcome"),
                       prefix="If a copy of this letter did reach the recipient mailbox: ")
    elif state == "unknown":
        guidance["next"] = "Check this ID before acting. An uncertain send can already have reached the recipient."
        claude_options(result.get("recipient_wake_outcome"))
    elif state == "submitted":
        guidance["next"] = (
            "Report the confirmed stage. Check this ID later only if the task needs more evidence."
            if intent in {"inform", "invite"} else
            "When the task needs a read, reply or action, recheck this ID after a bounded interval. "
            "If still pending, report the observed stage and obstacle. Keep the same letter.")
        claude_options(result.get("recipient_wake_outcome"),
                       prefix="Once the letter is in the recipient mailbox: ")
    elif state == "queued":
        guidance["next"] = "Keep the existing queue item. Check this ID later if the task needs a read or reply."
        claude_options(result.get("recipient_wake_outcome"))
        mailbox_options(result.get("recipient_wake_outcome"))
    elif state == "pending_wake":
        native = submission.get("session_status")
        # The send result drops the top-level native error; the stored attempt keeps its code.
        attempt_obj = submission.get("native_attempt") or {}
        error = attempt_obj.get("error_code") or error
        pending_info = _pending_view(result, submission, dispatch)
        w_action = pending_info["wake_action"]
        if w_action.get("static"):
            guidance["reason"] = w_action["reason"]
        elif w_action.get("reason") == "wake_ledger_unavailable":
            guidance["reason"] = "wake_ledger_unavailable"
        elif native in _OBSTACLES or error == "SESSION_RECEIVER_NOT_REGISTERED":
            guidance["reason"] = native if native in _OBSTACLES else error
        elif (pending_info["native_route"].get("outcome") in {"not_submitted", "refused_before_write", "stopped_before_write"}
              and (pending_info["native_route"].get("diagnostic_code") or error)):
            guidance["reason"] = pending_info["native_route"].get("diagnostic_code") or error
        elif pending_info["native_route"].get("diagnostic_code") or error:
            guidance["reason"] = pending_info["native_route"].get("diagnostic_code") or error
        guidance.update(pending_info)
        outcome_view = outcome_for(state, pending_info)
        if target or result.get("client") or submission.get("client"):
            result["recipient_wake_outcome"] = outcome_view
        hook_text = claude_hook_state.sender_guidance(outcome_view)
        # R06 (D124 item 5): a Claude chat this letter has not reached now gets workable alternatives below.
        unreached = bool(target) and _claude_unreached(target, delivery_client, outcome_view,
                                                       as_of=result.get("queried_at"), submission=submission)
        reach_hook, reach_wait = _claude_reach_facts(target, attempt_obj, outcome_view) if unreached else (None, None)
        hook_said = False
        if w_action.get("static"):
            if w_action["reason"] == "host_contract_changed":
                next_txt = (
                    "This letter is in the recipient mailbox, and automatic wake polling is stopped because the "
                    "running host version is unverified. Activating the existing Claude Desktop window will not "
                    "resolve this cause; upgrade xdev on the receiving device or enable a verified file-hook or "
                    "official-channel receiver."
                )
                if reach_hook == "set_up":
                    # R06 (G1b): the hook is already set up; do not advise enabling it again.
                    hook_said = True
                    next_txt = (
                        "This letter is in the recipient mailbox, and automatic wake polling is stopped because the "
                        "running host version is unverified. Activating the existing Claude Desktop window will not "
                        "resolve this cause. xdev's verified file hook is already set up for this chat's Claude "
                        "profile; it takes effect when the chat next starts or is resumed, and that start reminds "
                        "the chat of this letter. Upgrading xdev on the receiving device or an official-channel "
                        "receiver also resolves it."
                    )
                if _local_hook_route(target):
                    next_txt = ("This letter is in the recipient mailbox, and automatic wake polling is stopped because "
                                "the running host version does not accept immediate delivery. " + claude_hook_state.HOOK_QUEUE_NEXT)
                if outcome_view["retry"] == "on_receiver_change":
                    next_txt += " Automatic re-delivery will trigger if the receiver version or setup changes within 24 hours."
            elif w_action["reason"] == "file_hook_profile_not_enrolled":
                # R06 (AG-06 6C): a profile path with spaces is quoted like every other command shown.
                next_txt = (
                    f"The target Claude configuration directory has not enabled the Claude file hook; run "
                    f"{_enable_hook_cmd((target or {}).get('claude_home'))}."
                )
                if outcome_view["retry"] == "on_receiver_change":
                    next_txt += " Automatic re-delivery will trigger within 24 hours once the profile hook is enabled."
            elif outcome_view["retry"] == "none":
                next_txt = (
                    "This letter is in the recipient mailbox, and this letter will not be re-delivered automatically. "
                    "Disambiguate or enable the target receiver before sending again, or have the chat read its inbox."
                )
            else:
                next_txt = (
                    "This letter is in the recipient mailbox; automatic wake polling is parked and will automatically "
                    "re-deliver if the receiver setup changes within 24 hours, or have the addressed chat read directly from its inbox."
                )
            guidance["confirmed"] = (
                f"The addressed chat was not woken ({w_action['reason']})"
                + ("; this letter will not be re-delivered automatically. "
                   if outcome_view["retry"] == "none" else
                   "; automatic re-delivery will run if the receiver setup changes within 24 hours. ")
                + "Recipient mailbox has the letter."
            )
            guidance["next"] = next_txt
            if "next_action" in result:
                result["next_action"] = next_txt
        elif w_action["state"] == "stopped" and w_action.get("reason") != "recovery_window_ended":
            guidance["confirmed"] = (
                f"The addressed chat was not woken ({guidance.get('reason') or w_action['reason']}); "
                "this letter will not be re-delivered automatically. Recipient mailbox has the letter."
            )
            guidance["next"] = STOPPED_WAKE_NEXT
            if "next_action" in result:
                result["next_action"] = STOPPED_WAKE_NEXT
        elif w_action["state"] == "on_next_start" and hook_text and outcome_view.get("wake_route"):
            # R06 (refute1 I1): the chat has been reminded since the send (e.g. at its restart); say so with the
            # reminder's route and time instead of the send-time "engine exited".
            guidance["confirmed"], guidance["next"] = hook_text
            if "next_action" in result:
                result["next_action"] = hook_text[1]
        elif w_action["state"] == "on_next_start":
            r_code = w_action.get("reason") or "engine_exited"
            bg_sched = w_action.get("background_recovery_scheduled") is True
            if r_code == "hook_not_started":
                cause_txt = "The addressed chat has not started its file-hook listener yet (hook_not_started)"
            else:
                cause_txt = f"The addressed chat's engine has exited ({r_code})"
            sched_txt = (
                "the reminder is recorded for its next SessionStart (with bounded background wake recovery also scheduled)."
                if bg_sched else
                "the reminder is recorded for its next SessionStart."
            )
            guidance["confirmed"] = f"{cause_txt}; {sched_txt} Recipient mailbox has the letter."
            next_on_start = ON_NEXT_START_WAKE_NEXT
            if bg_sched:
                next_on_start += " Bounded background wake recovery will also deliver automatically once a live receiver becomes available."
            if r_code == "engine_exited" and not (target or {}).get("claude_home"):
                next_on_start += (
                    " If the target chat is now running in a newly created Claude configuration directory, "
                    "run xdev ai --enable-claude-hook --claude-home <new-config-dir> on that directory."
                )
            guidance["next"] = next_on_start
            if "next_action" in result:
                result["next_action"] = next_on_start
        elif hook_text:
            # P1 (5b): recipient_not_consuming / real-time or next-start reminder / unconfirmed or lost watch.
            guidance["confirmed"], guidance["next"] = hook_text
            if "next_action" in result:
                result["next_action"] = hook_text[1]
        elif outcome_view.get("listener_state") == "listener_unverified":
            guidance["confirmed"] = (
                "A file-hook pulse was written without an attested live engine process (listener_unverified); "
                "recipient mailbox has the letter and admission is unconfirmed."
            )
            guidance["next"] = PENDING_WAKE_NEXT
        elif w_action["state"] == "recovery_scheduled":
            guidance["confirmed"] = (
                f"The addressed chat was not woken on this attempt ({guidance.get('reason') or w_action['reason']}); "
                "recipient mailbox has the letter and bounded wake recovery is scheduled."
            )
            guidance["next"] = PENDING_WAKE_NEXT
            notif = submission.get("session_notification") or {}
            adv = notif.get("hook_profile_advisory")
            if adv in {"file_hook_profile_not_enrolled", "file_hook_profile_disabled"}:
                guidance["hook_profile_advisory"] = adv
                guidance["next"] += (
                    f" Note: target configuration directory has not enabled the Claude file hook ({adv}); "
                    f"run {_enable_hook_cmd((target or {}).get('claude_home'))}."
                )
        else:
            guidance["next"] = PENDING_WAKE_NEXT
        if unreached:
            options, extra_txt = claude_hook_state.claude_alternatives(
                target["session"], identifier, claude_home=target.get("claude_home"), status_args=status_args,
                hook=reach_hook, wait_hook=reach_wait, hook_said=hook_said)
            guidance["alternatives"] = options
            guidance["next"] = (guidance.get("next") or PENDING_WAKE_NEXT) + " " + extra_txt
            if "next_action" in result:
                result["next_action"] = guidance["next"]
        else:
            mailbox_options(outcome_view)
        if target:
            diagnostic =result.get("recipe_signal") or (submission.get("native_attempt") or {}).get("recipe_signal")
            alternate = ("file_hook_queue" if diagnostic and (reach_hook == "set_up" or _local_hook_route(target))
                         else None)
            detail = recipe_guidance.sender_feedback(diagnostic, delivery_client, target["session"], identifier,
                                                     alternate_route=alternate)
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
    elif state == "accepted" and isinstance(result.get("recipient_wake_outcome"), dict) and (
            result["recipient_wake_outcome"].get("woken") is not True):
        # R06 (refute2 N1, refute4 X2, AG-04, D124 item 5): the host accepted xdev's note, but the chat has not been
        # shown to take it up. Every client gets the honest wording (sender_guidance), not only Claude past the
        # window; past TAKE_UP_SECONDS an unverified placement is said to be aged, and a chat not reached gets the
        # workable alternatives (Claude: claude_alternatives; others: its own mailbox).
        outcome_view = result["recipient_wake_outcome"]
        hook_text = claude_hook_state.sender_guidance(outcome_view)
        if hook_text:
            guidance["confirmed"], guidance["next"] = hook_text
        elif outcome_view.get("placement") == "unverified":
            guidance["confirmed"] = (
                "The recipient's host accepted xdev's note for the original session, but where it was placed (the "
                "current turn or a later one) and whether the chat took it up are not verified "
                f"({outcome_view.get('reason')}). The recipient mailbox has the letter.")
            guidance["next"] = "Check this ID later for a read or linked reply. Keep the same letter."
        else:
            guidance["next"] = "Check this ID later for a read or linked reply. Keep the same letter."
        unverified = outcome_view.get("reason") == "admitted_placement_unverified" or outcome_view.get(
            "placement") == "unverified"
        when = outcome_view.get("admitted_at")
        # Aged only on a known acceptance time (this sender's clock); an undated acceptance is not said to be old.
        then, checked = contact._timestamp(when), contact._timestamp(result.get("queried_at") or contact.now())
        aged = bool(unverified and then and checked
                    and (checked - then).total_seconds() > claude_hook_state.TAKE_UP_SECONDS)
        if aged:
            guidance["confirmed"] += (
                f" More than {claude_hook_state.TAKE_UP_SECONDS} s have passed since that acceptance (at {when}) "
                "and the chat has not read the letter.")
            guidance["take_up_window"] = {"seconds": claude_hook_state.TAKE_UP_SECONDS, "state": "passed",
                                          "checked_at": result.get("queried_at") or contact.now()}
        if "next_action" in result:
            result["next_action"] = guidance["next"]
        if physical == "claude":
            claude_options(outcome_view)
        elif aged or outcome_view.get("reason") in {"admitted_not_taken_up", "admission_time_unreported"}:
            mailbox_options(outcome_view)
    elif intent in {"inform", "invite"}:
        guidance["next"] = "Report the confirmed stage. Check this ID later only if the task needs more evidence."
    else:
        guidance["next"] = ("When the task needs a read, reply or action, recheck this ID after a bounded interval. "
                            "If still pending, report the observed stage and obstacle. Keep the same letter.")


def _expected_change(result):
    """Name the next useful evidence. This is not a timer or a promise of a reply."""
    state = result["delivery"]["state"]
    guidance = result.get("follow_up", {})
    report = guidance.get("recipient_report", {})
    if state in {"replied", "withdrawn", "mailbox_received", "failed"}:
        return "none_required"
    if report.get("work_state") == "blocked":
        return "blocked_until_conditions_change"
    if report.get("reply_intent") == "will_reply":
        return "linked_reply"
    if report.get("work_state") == "in_progress":
        return "work_update"
    if report.get("reply_intent") == "no_reply" or report.get("work_state") == "completed":
        return "none_required"
    if state == "read":
        intent = (result.get("dispatch") or {}).get("intent")
        return {"request_reply": "linked_reply", "request_action": "work_update_or_reply"}.get(intent, "none_required")
    if state == "pending_wake":
        wake_action = guidance.get("wake_action", {})
        wake = wake_action.get("state")
        if wake == "stopped":
            r_out = result.get("recipient_wake_outcome") or {}
            return "receiver_change_required" if (wake_action.get("static") and r_out.get("retry") == "on_receiver_change") else "none_scheduled"
        if wake == "on_next_start":
            if (result.get("recipient_wake_outcome") or {}).get("wake_route"):
                return "evidence_for_same_id"  # R06 (refute1 I1): already reminded since the send
            return "wake_on_next_session_start"
        if wake == "recovery_scheduled":
            return "wake_attempt"
        return "evidence_for_same_id"
    return {"accepted": "recipient_read_or_reply", "queued": "recipient_read_or_reply",
            "submitted": "mailbox_receipt"}.get(state, "evidence_for_same_id")


def guide(result, args):
    """Add current guidance to the public result, including each independent group copy."""
    if "deliveries" in result:
        for item in result["deliveries"]:
            _guide_letter(item, args, group_copy=True,
                          group_preflight_rejected=result.get("status") == "group_preflight_rejected")
    else:
        _guide_letter(result, args)
        if (getattr(args, "action", None) == "status" and result.get("ok")
                and result.get("scope") != "recipient_mailbox" and result.get("delivery", {}).get("state") in _CONFIRMED):
            result["expected_change"] = _expected_change(result)
