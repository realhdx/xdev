"""CLI and SSH entry point of CrossDeviceCollab."""

import argparse
import hashlib
from functools import partial
import json
import os
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from src.runtime import commands, transport
from src.runtime.device_names import REPORT_CARRIERS
from src.adapters import sessions
from src.adapters.delivery_contract import select_delivery, acceptance
from src.cli import contact
from src.cli.letters import read_body_file


def _request(root, service, action, payload):
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a JSON object")
    if service == "exec" and action == "run":
        result = commands.run(payload)
    elif service == "job" and action in {"start", "status", "log", "cancel"}:
        from src.runtime import jobs
        result = jobs.handle(root / "state", action, payload)
    elif service == "msg" and action in {"deliver", "list", "wait", "receipt", "publish", "listen"}:
        from src.runtime import messages
        if action == "deliver" and not transport.directory(root).same(payload.get("to"), transport.node(root)):
            raise ValueError("Recipient does not match this device")
        result = messages.handle(root, action, payload)
    elif service == "system" and action == "who":
        result = {**transport.directory(root).describe(), "home": str(root)}
    elif service == "surface":
        from src.runtime import surfaces
        result = surfaces.handle(root, action, payload)
    elif service == "ai" and action == "notify":
        from src.runtime import session_relay
        result = session_relay.notify_local(root, payload)
        recovery = session_relay._schedule_recovery(root, "local", None, payload, result)
        if recovery.get("scheduled"):
            result = {**result, "wake_recovery": {"scheduled": True, "worker": recovery["worker"]}}
        elif recovery["status"] == "unverified":
            result = {**result, "wake_recovery": {"scheduled": False, "worker": "unconfirmed"}}
    else:
        raise ValueError("Unknown operation")
    return {"ok": True, **result}


def _call(root, host, service, action, payload, timeout=60, *, direct=False):
    if host == "local" or transport.resolve(root, host) == transport.node(root):
        return _request(root, service, action, payload)
    if service == "msg":
        from src.runtime import messages
        payload = messages.mail_payload(root, payload)
    message = {"service": service, "action": action, "payload": payload, "expected_device": transport.resolve(root, host)}
    if direct:
        return transport.peer_request(host, message, timeout, root=root, direct=True)
    return transport.peer_request(host, message, timeout, root=root)


def _emit(result):
    from src.runtime.cli_result import collecting
    if collecting():
        return result
    sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return 0 if result.get("ok") else 1


def _error(exc):
    return {"ok": False, "error_code": type(exc).__name__, "error_message": str(exc)}


def _serve_one(root, *, mailbox_sender=None):
    try:
        raw = sys.stdin.buffer.read(1_000_001)
        if len(raw) > 1_000_000:
            raise ValueError("Request exceeds 1 MB")
        message = json.loads(raw.decode("utf-8"))
        if not isinstance(message, dict):
            raise ValueError("Expected a JSON object")
        if mailbox_sender is not None:
            from src.runtime import ssh_mail
            return _emit(ssh_mail.receive(root, mailbox_sender, message))
        if "expected_device" in message and not transport.directory(root).same(message["expected_device"], transport.node(root)):
            raise ValueError("The selected SSH route reached a different xdev device; check pairing")
        service, action = message.get("service"), message.get("action")
        if service == "surface":
            from src.runtime import surfaces
            payload = message.get("payload")
            if not isinstance(payload, dict):
                raise ValueError("Expected a surface request object")
            return _emit(surfaces.handle(root, action, payload, remote=True))
        if service == "msg" and action in {"publish", "listen"}:
            raise ValueError("Broker setup and actions are local only")
        if service == "msg" and action == "control":
            from src.runtime import mail_control_ssh
            return _emit(mail_control_ssh.receive(root, message.get("payload")))
        result = _request(root, service, action, message.get("payload", {}))
        if (service, action) == ("ai", "notify"):
            from src.runtime import mail_contact
            diagnostic = mail_contact.native_recipe_signal(result)
            result.pop("recipe_feedback", None)
            if diagnostic:
                result["recipe_feedback"] = diagnostic
        return _emit(result)
    except (OSError, ValueError, RuntimeError) as exc:
        return _emit(_error(exc))


def _host(parser):
    parser.add_argument("--host", default="local", help="A paired device name or alias, or local")


def _command(parser):
    _host(parser)
    parser.add_argument("--cwd", help="Working directory on the target")
    parser.add_argument("--wsl", nargs="?", const="Ubuntu", help="Run in the specified WSL distribution")
    parser.add_argument("argv", nargs=argparse.REMAINDER, metavar="-- EXECUTABLE ARGS")


def _parser(parser_class=argparse.ArgumentParser, *, local_mail_input=True, defer_required_mail_args=False):
    parser = parser_class(prog="xdev", description="Exchange messages between named AI sessions and operate paired devices")
    product = json.loads((Path(__file__).resolve().parents[1] / "product.json").read_text(encoding="utf-8"))
    parser.add_argument("--version", action="version",
                        version=f"{product['product']} {product['version']} ({product['series']})")
    sub = parser.add_subparsers(dest="service", required=True)
    guide = sub.add_parser("help", help="Choose a tool, set up xdev, or inspect a command")
    guide.add_argument("topic", nargs="?", default="choose", help="choose, onboard, file, exec, job, msg, ai, recipe or surface")
    guide.add_argument("operation", nargs="?", default="", help="Operation, or en/zh for choose and onboard")
    from src.runtime import surfaces
    surfaces.add_parser(sub)
    sub.add_parser("file", help="Remote file operations. See xdev file --help")
    sub.add_parser("mcp", help="Run the optional local MCP stdio adapter")
    who = sub.add_parser("who", help="Confirm the target device")
    _host(who)
    exe = sub.add_parser("exec", help="Run a short foreground command")
    exe.add_argument("--timeout", type=float, default=60)
    _command(exe)

    job = sub.add_parser("job", help="Start and inspect jobs owned by the target machine")
    actions = job.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start")
    start.add_argument("--id")
    _command(start)
    for name in ("status", "log", "cancel"):
        p = actions.add_parser(name)
        _host(p)
        p.add_argument("id")
        if name == "log":
            p.add_argument("--stream", choices=("stdout", "stderr"), default="stdout")
            p.add_argument("--offset", type=int, default=0)
            p.add_argument("--limit", type=int, default=32768)

    msg = sub.add_parser("msg", help="Deliver and receive messages independently of commands")
    actions = msg.add_subparsers(dest="action", required=True)
    send = actions.add_parser("send", description=(
        "Send to a device inbox. To notify an AI session on that device, supply both "
        "--client and --session. Admission/queue acceptance does not prove model processing."))
    forward = actions.add_parser("forward", help="Send your comment with a copy of a received letter")
    reply = actions.add_parser("reply", help="Reply to one message; its saved address supplies the destination")
    for command in (send, forward, reply):
        ai_delivery = command.add_mutually_exclusive_group()
        ai_delivery.add_argument("--steer", action="store_true", help="Request current-turn delivery on a supported receiver")
        ai_delivery.add_argument("--queue", action="store_true", help="Allow this letter to arrive in a later turn. Use --return-queue to select delayed replies to you.")
        ai_delivery.add_argument("--idle-only", action="store_true", help="Defer delivery while the target chat is active or unverified")
    # The mail tool checks required operands after argparse identifies unconsumed options.
    id_nargs = "?" if defer_required_mail_args else None
    forward.add_argument("message_id", nargs=id_nargs)
    send.add_argument("--forward-of", help="Forward this received letter through the standard send action")
    for command in (send, forward):
        command.add_argument("--intent", choices=contact.INTENTS,
                             help="Describe whether this letter informs, invites, requests a reply or requests action")
        command.add_argument("--quote", help="On a forward, mark a verbatim excerpt of the original")
        command.add_argument("--excerpt-only", action="store_true", help="Include only the selected excerpt")
        command.add_argument("--to", help="Recipient device name or alias; optional for a routed --reply-to")
        command.add_argument("--id")
        command.add_argument("--subject", help="Short topic. The original topic or a short body preview is used by default")
        command.add_argument("--from-client", help="Sending client when its host supplies no chat identity")
        command.add_argument("--from-session", help="Stable ID of the sending chat on this device")
        command.add_argument("--from-profile", help="Absolute profile directory when the chat address uses one")
        command.add_argument("--as-device", action="store_true", help="Send as a device program without a chat identity")
        command.add_argument("--reply-to")
        command.add_argument("--kind", choices=("message", "reply", "receipt"), default="message")
    for command in (send, forward, reply):
        command.add_argument("--return-client", type=sessions.client_name)
        command.add_argument("--return-session", help="Callback chat to notify on substantive replies")
        command.add_argument("--return-host", help="Return device name or alias (default: this device)")
        command.add_argument("--return-codex-home", help="Absolute Codex home for the return chat")
        command.add_argument("--return-claude-home", help="Absolute Claude home for the return chat")
        command.add_argument("--return-queue", action="store_true",
                          help="Accept delayed replies at this return address. Use --queue for delivery of this letter.")
        command.add_argument("--one-way", action="store_true", help="Explicitly send an AI notice without a return chat")
    for command in (send, forward):
        command.add_argument("--wait-reply", type=float, metavar="SECONDS",
                          help="On a first message, return the peer's substantive reply in this same call (0-120 seconds)")
        command.add_argument("--delivery-report", action="store_true", help="Request a silent report of inbox delivery and host admission")
        command.add_argument("--transport", choices=("auto", "direct", "ssh", "nats", *REPORT_CARRIERS), default="auto")
        command.add_argument("--client", type=sessions.client_name,
                          help="Notify this AI client on the recipient device after inbox delivery; requires --session")
        command.add_argument("--session", help="Existing AI session ID on the recipient device; requires --client")
        command.add_argument("--codex-home", help="Existing absolute Codex home on the recipient device; only --client codex")
        command.add_argument("--claude-home", help="Claude config home on the recipient device containing sessions/; only --client claude")
        source = command.add_mutually_exclusive_group()
        source.add_argument("--text", help="Inline message body or forwarding comment; may contain line breaks")
        if local_mail_input:
            source.add_argument("--text-file", type=Path)
            source.add_argument("--stdin", action="store_true")
        else:
            command.set_defaults(text_file=None, stdin=False)
        command.add_argument("--also", action="append", nargs=3, default=[], metavar=("DEVICE", "CLIENT", "SESSION"),
                             help="Also deliver a separate copy to this discussion member (repeatable)")
        command.add_argument("--also-profile", action="append", nargs=4, default=[],
                             metavar=("DEVICE", "CLIENT", "SESSION", "PROFILE"),
                             help="Address an additional chat in a specific profile")
    reply.add_argument("message_id", nargs=id_nargs)
    reply_body = reply.add_mutually_exclusive_group(required=not defer_required_mail_args)
    reply_body.add_argument("--text", help="Reply body; tool callers may pass multiline text directly")
    if local_mail_input:
        reply_body.add_argument("--text-file", type=Path, metavar="PATH",
                                help="Read the reply from a local UTF-8 file (optional BOM), preserving line endings")
    reply.add_argument("--intent", choices=contact.INTENTS)
    reply.add_argument("--subject", help="Change the topic of this reply")
    reply.add_argument("--id", help="Stable ID for this reply")
    reply.add_argument("--delivery-report", action="store_true")
    reply.add_argument("--transport", choices=("auto", "direct", "ssh", "nats", *REPORT_CARRIERS))
    reply.add_argument("--from-client")
    reply.add_argument("--from-session")
    reply.add_argument("--from-profile")
    reply.add_argument("--audience", choices=("callback", "sender", "original-author", "authors", "all"),
                       default="callback", help="Use the stored return address, sender, original author, both authors, or discussion")
    status = actions.add_parser("status", help="Check the route and any delivery report for your outgoing message")
    status.add_argument("id")
    status.add_argument("--as-client")
    status.add_argument("--as-session")
    status.add_argument("--as-profile")
    status.add_argument("--as-device", action="store_true", help="For a message sent by a device program")
    contact.arguments(actions, status)
    actions.add_parser("whoami", help="Show the calling chat and how it was identified")
    bind = actions.add_parser("bind", help="CAS-add a callback to one existing local legacy message")
    bind.add_argument("id")
    bind.add_argument("--return-host", required=True)
    bind.add_argument("--return-client", type=sessions.client_name, required=True)
    bind.add_argument("--return-session", required=True)
    bind.add_argument("--return-codex-home")
    bind.add_argument("--return-claude-home")
    bind.add_argument("--return-queue", action="store_true")
    bind.add_argument("--client", type=sessions.client_name)
    bind.add_argument("--session")
    bind.add_argument("--codex-home")
    bind.add_argument("--claude-home")
    for name in ("inbox", "wait", "receipt"):
        p = actions.add_parser(name, aliases={"inbox": ["list"], "receipt": ["read"]}.get(name, []))
        _host(p)
        p.add_argument("--as-client", help="Identify this caller's client when the host supplies no identity")
        p.add_argument("--as-session", help="Stable ID of this caller's chat on its own device")
        p.add_argument("--as-profile", help="Absolute profile directory when the chat address uses one")
        if name == "receipt":
            p.add_argument("id")
            continue
        p.add_argument("--device-inbox", action="store_true", help="Explicitly inspect the device-wide inbox")
        p.add_argument("--from-client", help="Filter by author; use with --from-session")
        p.add_argument("--from-session")
        p.add_argument("--from-profile")
        p.add_argument("--to-client", help="Filter by recipient; use with --to-session")
        p.add_argument("--to-session")
        p.add_argument("--to-profile")
        p.add_argument("--after", "--after-seq", type=int,
                       help="Resume after this inbox sequence; use the cursor from the previous result")
        p.add_argument("--from", dest="sender", help="Filter mail by the sender's registered device name or alias")
        p.add_argument("--reply-to")
        p.add_argument("--group-id", help="Only letters in this discussion")
        p.add_argument("--subject", help="Find a literal substring in the topic")
        p.add_argument("--substantive-only", action="store_true", help="Only replies to a message, excluding pure receipts")
        p.add_argument("--unread-only", action="store_true", help="Return messages without an explicit read receipt")
        if name == "wait":
            p.add_argument("--id")
            p.add_argument("--timeout", type=float, default=30)
        else:
            p.add_argument("--limit", type=int, default=25)
            p.add_argument("--wait", dest="inbox_wait", type=float, metavar="SECONDS",
                           help="Wait once (0–60s) for this local chat's mail summaries. Starts with unread mail; "
                                "resume with --after-seq CURSOR. Excludes pure receipts. Limit 1–100.")
    listen = actions.add_parser("listen", help="Receive mail from the selected relay or private queue")
    listen.add_argument("--timeout", type=float, default=30)
    listen.add_argument("--limit", type=int, default=25)
    listen.add_argument("--transport", choices=("nats", *REPORT_CARRIERS), default="nats")
    listen.add_argument("--follow", action="store_true", help="Keep receiving relay mail until interrupted; emit one JSON event at a time")
    events = actions.add_parser("events", help="Read committed local mailbox arrival events without reading letters")
    events.add_argument("--transport", choices=("github",), default="github")
    events.add_argument("--after", type=int, default=0, help="Resume after next_after from the previous event listing")
    events.add_argument("--limit", type=int, default=25)
    subscriber = actions.add_parser("host-events", help="Stream new authenticated mail events to a local host plugin over its pipes")
    subscriber.add_argument("--peer", required=True, help="Paired sender device")
    subscriber.add_argument("--client", required=True, help="Local host application")
    subscriber.add_argument("--session", required=True, help="Existing original chat owned by the host")
    subscriber.add_argument("--profile", help="Local profile bound to that chat")
    recipe = sub.add_parser("recipe", help="Inspect and manage the local adapter's learned delivery preferences")
    recipe.add_argument("action", choices=("scopes", "list", "retire", "reopen", "release"))
    recipe.add_argument("label", nargs="?", help="Exact recipe name; release requires the current primary name")
    recipe.add_argument("--client", type=sessions.client_name, help="Client whose learned preferences to manage")
    recipe.add_argument("--scope", help="Exact configuration scope from scopes; defaults to the client's built-in scope")
    recipe.add_argument("--after-id", type=int, help="Continue a scopes listing from its returned cursor")
    ai = sub.add_parser("ai", help="Notify an existing local AI session about a received message")
    ai.add_argument("--client", type=sessions.client_name,
                    help="AI client (default: opencode); Codex uses its official queue without --resume")
    ai.add_argument("--session", help="Existing local client session ID; DSH also accepts its native session-UUID")
    ai.add_argument("--codex-home", help="Existing Codex home; defaults to XDEV_CODEX_HOME, CODEX_HOME or ~/.codex")
    ai.add_argument("--claude-home", help="Existing target Claude config home containing sessions/")
    ai.add_argument("--recipe-policy", choices=("candidate", "temporary", "permanent"),
                    help="Local CLI: recheck an addressed letter using its original delivery mode; learn only from verified admission")
    ai_action = ai.add_mutually_exclusive_group()
    ai_action.add_argument("--check", action="store_true", help="Read-only readiness check for one identified local chat")
    ai_action.add_argument("--capabilities", action="store_true", help="Show static adapter contracts without probing hosts or sending")
    ai_action.add_argument("--discover", action="store_true", help="Find existing local chat addresses without reading messages or starting a model")
    ai_action.add_argument("--register", action="store_true", help="Register this Codex executor's own native receiver; never a different chat")
    delivery = ai.add_mutually_exclusive_group()
    delivery.add_argument("--steer", action="store_true", help="DSH/OpenCode: current-turn delivery at its next native step (default)")
    delivery.add_argument("--queue", action="store_true", help="Explicitly wait for the next turn")
    delivery.add_argument("--idle-only", action="store_true", help="DSH/OpenCode: defer when observed active")
    ai.add_argument("id", nargs="?", help="Local inbox message ID")
    return parser


def _args(values):
    argv = values.pop("argv")
    values["argv"] = argv[1:] if argv[:1] == ["--"] else argv
    return values


def _register_caller(root, *, allow_cli_env=True):
    """Use only this call's host context, or this actual CLI executor's own env."""
    from src.adapters import caller_context, codex_receiver
    from src.runtime.cli_result import collecting
    caller = caller_context.current()
    if caller["status"] == "ready" and caller["client"] == "codex":
        return codex_receiver.register(root, caller["session"])
    if allow_cli_env and not collecting() and os.environ.get("CODEX_THREAD_ID"):
        with caller_context.bind({"threadId": os.environ["CODEX_THREAD_ID"]}):
            own = caller_context.current()
            if own["status"] == "ready":
                return codex_receiver.register(root, own["session"], source="own_cli_host")
    return {"ok": False, "status": "not_registered", "error_code": "CODEX_CALLER_UNIDENTIFIED"}


def _address(device, client, session, profile=None):
    from src.runtime import messages
    if client is None and session is None and profile is None:
        return None
    if not client or not session:
        raise ValueError("Supply both client and session to identify a chat")
    address = {"device": device, "client": client, "session": session}
    if profile is not None:
        key = sessions.ADAPTERS.get(client, {}).get("profile_field")
        if not key:
            raise ValueError("This client's chat identity has no profile directory")
        address[key] = profile
    return messages.normalize_participant(address)


def _actor(origin, client=None, session=None, *, as_device=False, profile=None):
    from src.adapters import caller_context
    from src.runtime.cli_result import collecting
    declared = _address(origin, client, session)
    caller = caller_context.current()
    if caller["status"] == "conflict" or caller["source"] == "invalid_mcp_meta":
        raise ValueError("The host supplied conflicting or invalid chat identity")
    actual, source = None, "unknown"
    if caller["status"] == "ready":
        actual = _address(origin, caller["client"], caller["session"])
        source = "cli_host" if caller["source"] in {"official_channel_hook", "dsh_host_tool"} else "mcp_metadata"
    elif not collecting() and os.environ.get("CODEX_THREAD_ID"):
        actual = _address(origin, "codex", os.environ["CODEX_THREAD_ID"])
        source = "cli_host"
    if as_device:
        if declared or actual:
            raise ValueError("--as-device is reserved for a device program without a chat identity")
        return None, "unknown"
    if actual and declared and actual != declared:
        raise ValueError("Declared chat conflicts with the calling host's chat")
    actor = actual or declared
    if profile is not None:
        actor = _address(origin, (actor or {}).get("client"), (actor or {}).get("session"), profile)
    return actor, source if actual else ("explicit" if declared else "unknown")


def _queue_only(client):
    return sessions.descriptor(client).get("delivery_options") == ["queue"]


def _legacy_callback(args, endpoint, received_at=None):
    """Reconstruct the 1.1.2 callback solely to recognize an existing operation."""
    if not endpoint or not endpoint.get("client"):
        return endpoint
    if received_at and not args.return_client:
        return received_at
    if args.return_queue or (not args.return_client and sessions.descriptor(endpoint["client"]).get("backend") == "official_mcp_channel"):
        return endpoint
    return {k: v for k, v in endpoint.items() if k != "delivery"}


def _return_endpoint(root, args, origin, actor=None, *, received_at=None):
    from src.runtime import messages
    if args.wait_reply is not None:
        if not 0 <= args.wait_reply <= 120:
            raise ValueError("--wait-reply must be within 0 to 120 seconds")
        if (args.kind != "message" or args.reply_to or args.one_way or args.return_client or
                args.return_session or args.return_host or args.return_codex_home or args.return_claude_home or args.return_queue):
            raise ValueError("Use --wait-reply on an initial message as its sole return route")
        return {"device": origin, "channel": "tool_result", "request_id": args.id}
    client, session = args.return_client, args.return_session
    explicit = client is not None or session is not None or args.return_host is not None
    if args.one_way:
        if explicit or args.return_codex_home or args.return_claude_home or args.return_queue:
            raise ValueError("--one-way conflicts with an explicit return address")
        return None
    if explicit and (client is None or session is None):
        raise ValueError("Return routing requires --return-client and --return-session")
    if received_at and not explicit:
        endpoint = {key: value for key, value in received_at.items() if key != "delivery"}
        client, session = endpoint["client"], endpoint["session"]
        from src.adapters import caller_context
        caller = caller_context.current()
        if (caller["source"] == "official_channel_hook" and caller["session"] == session
                and sessions.descriptor(caller["client"]).get("physical_client") == client
                and not (endpoint.get("claude_home") or endpoint.get("codex_home")
                         or args.return_claude_home or args.return_codex_home)
                and messages.matches_participant(actor, messages.normalize_participant(endpoint), exact=True, root=root)):
            # The original addressee is this bound chat. Its own channel accepts queued callbacks.
            client = endpoint["client"] = caller["client"]
    elif not explicit and actor and sessions.receiver_bound(root, actor["client"], actor["session"]):
        from src.adapters import caller_context
        client = caller_context.current().get("client") or args.from_client or actor["client"]
        session = actor["session"]
    if client is None:
        if args.return_queue:
            raise ValueError(
                "--return-queue sets the placement of replies back to this chat. Check msg whoami; "
                "if unidentified, supply this chat's verified --from-client and --from-session. "
                "Set its return address with --return-client and --return-session. "
                "--return-queue 用于后续回信。请核对本聊天的发件身份，缺回址时提供本聊天已核实的回信地址。")
        if args.return_codex_home or args.return_claude_home:
            raise ValueError("Return profile requires an identified return chat")
        return None
    if not received_at or explicit:
        device = transport.resolve(root, args.return_host) if args.return_host is not None else origin
        endpoint = {"device": device, "client": client, "session": session}
        if not explicit and actor:
            endpoint.update({k: actor[k] for k in ("codex_home", "claude_home") if k in actor})
    if args.return_queue or _queue_only(client):
        endpoint["delivery"] = "queue"
    endpoint.update({key: value for key, value in (
        ("codex_home", args.return_codex_home), ("claude_home", args.return_claude_home)) if value is not None})
    return messages.normalize_reply_endpoint(endpoint)


_RETURN_INBOX_ONLY = ("This address's adapter will not try an automatic wake now; replies still reach this chat's inbox. "
                     "On an initial letter, --wait-reply receives the response in this call. Later, check with "
                     "msg wait --reply-to, or msg inbox with --as-client and --as-session.")
# A failed probe reports a fixed code. Exception text can name local paths and is never returned.
_PROBE_FAILURES = ((OSError, "probe_io_error"), (ValueError, "probe_invalid"))


def _return_readiness(root, endpoint, *, refresh=False):
    """Describe what the sender knows about the callback without waking a model.

    Built-in clients answer through sessions.readiness; this function maps the adapter's state
    onto the public fields and never names a client. Readiness never decides whether to send.
    """
    if not endpoint:
        return {"return_address_known": False, "bidirectional_ready": False, "return_session_status": "no_address"}
    if endpoint.get("channel") == "tool_result":
        return {"return_address_known": True, "bidirectional_ready": True, "return_session_status": "bounded_wait"}
    result = {"return_address_known": True, "bidirectional_ready": None, "return_session_status": "address_only"}
    if not transport.directory(root).same(endpoint["device"], transport.node(root)):
        return result
    client = endpoint["client"]
    official = (sessions.ADAPTERS.get(client) or {}).get("physical_client")

    if official in {"claude", "workbuddy"}:
        from src.adapters import official_channel
        try:
            if official_channel.inspect_registered(root, official, endpoint["session"]):
                return {**result, "return_session_status": "receiver_registered", "return_placement": "queue"}
        except (ValueError, OSError):
            return {**result, "return_session_status": "binding_unverified", "return_diagnostic": "probe_invalid"}
        return {**result, "bidirectional_ready": False, "return_session_status": "requires_activation",
                "return_diagnostic": "no_live_registration"}
    if client not in sessions.ADAPTERS:
        # Look only at local grants. Running a catalog would start another process
        # for each ordinary letter, and is unnecessary until delivery.
        from src.adapters import host_catalog, portable
        try:
            if portable.explicit(root, client, endpoint["session"]) is not None:
                result["return_session_status"] = "host_resolves_on_delivery"
            elif not host_catalog.sources(root, client):
                result.update(bidirectional_ready=False, return_session_status="no_host_receiver")
            # With a catalog grant, only the host can resolve the original chat.
        except (OSError, ValueError):
            result.update(return_session_status="binding_unverified", return_diagnostic="probe_invalid")
        return result
    profile = sessions.ADAPTERS[client].get("profile_field")
    try:
        selected_profile = endpoint.get(profile) if profile else None
        options = {"refresh": True} if refresh else {}
        if client == "claude" and endpoint.get("delivery") == "queue":
            options["allow_queue"] = True
        probe = sessions.readiness(root, client, endpoint["session"], selected_profile, **options)
    except Exception as exc:  # Advisory only: a failed probe never blocks or changes the send.
        code = next((code for kind, code in _PROBE_FAILURES if isinstance(exc, kind)), "probe_error")
        return {**result, "return_session_status": "binding_unverified", "return_diagnostic": code}
    state = probe["state"]
    if probe.get("excluded_route"):
        result["return_policy_excludes"] = probe["excluded_route"]
    if probe.get("queue_registration"):
        result["return_queue_registration"] = probe["queue_registration"]
    if state == "ready":
        if probe.get("resolution") == "registered_official_queue":
            result["return_placement"] = "queue"
        if probe.get("resolution") == "recent_exact_inspection":
            result["return_observation"] = "recent_exact_inspection"
        # Registered only shows that a wake can be attempted; admission stays unverified.
        result["return_session_status"] = ("host_resolves_on_delivery" if probe.get("resolution") == "host_checks_on_delivery"
                                           else "receiver_registered")
    elif state == "not_ready":
        # binding_unverified keeps its 1.1.2 meaning: the route is unverifiable, so bidirectional_ready stays null.
        if probe["status"] != "binding_unverified":
            result["bidirectional_ready"] = False
        result.update(return_session_status=probe["status"],
                      return_next_action=probe.get("next_action") or _RETURN_INBOX_ONLY)
        result.update({out: probe[key] for out, key in (("return_error_code", "error_code"), ("return_diagnostic", "reason"))
                       if key in probe})
    elif state in ("ambiguous", "incomplete"):
        result.update(return_session_status="binding_unverified", return_diagnostic=probe.get("reason") or state)
    return result


def _describe_receiver(root, client, session, readiness):
    from src.adapters.recipe_guidance import basic_check
    reason = readiness.get("return_diagnostic")
    detail = {"status": readiness.get("return_session_status"), "reason": reason}
    check = basic_check(client, session, detail, side="local", root=root)
    if readiness.get("return_queue_registration"):
        check["queue_registration"] = readiness["return_queue_registration"]
        if reason:
            check["reason"] = reason
    if readiness.get("return_policy_excludes"):
        check["policy_excludes"] = readiness["return_policy_excludes"]
        if reason:
            check["reason"] = reason
        if reason == "legacy_recipe_retired":
            check.update(stage="policy", observation="route_retired",
                         inspect=["Review this receiver's local choices with xdev recipe list --client claude."])
    if readiness.get("return_placement") == "queue":
        check["placement"] = "queue"
    return check


def _return_view(root, endpoint):
    readiness = _return_readiness(root, endpoint)
    status = readiness["return_session_status"]
    if status in {"requires_receiver_binding", "requires_activation", "no_host_receiver", "binding_unverified"}:
        readiness["receiver_check"] = _describe_receiver(root, endpoint["client"], endpoint["session"], readiness)
    return readiness


def _relay_carrier(name):
    if name == "github":
        from src.runtime import github_mail
        return github_mail
    if name == "sqs":
        from src.runtime import managed_queue
        return managed_queue
    from src.runtime import session_relay
    return session_relay


def _extensions_received(delivered, attachment, group, root=None):
    if not delivered.get("ok") or (attachment is None and group is None):
        return True
    copy = delivered.get("message") or {}
    if attachment is not None and (copy.get("letter_attachment") or {}).get("sha256") != attachment["sha256"]:
        return False
    if group is None or copy.get("group") == group:
        return True
    if not isinstance(copy.get("group"), dict):
        return False
    from src.runtime.correspondence import plan_group
    try:
        return plan_group(copy["group"], root) == plan_group(group, root)
    except (TypeError, ValueError, KeyError):
        return False


def _send(root, args, *, attachment=None, group=None, linked_to=None):
    result = _submit_letter(root, args, attachment=attachment, group=group, linked_to=linked_to)
    if "delivery" not in result and result.get("inbox_status") == "not_attempted":
        from src.runtime.delivery_status import summarize
        result.setdefault("id", args.id)
        result["delivery"] = summarize({**result, "status": "not_submitted"})
        if result.get("error_code") == "MESSAGE_RECALLED":
            result["delivery"]["retry"] = "never"
    return result


def _submit_letter(root, args, *, attachment=None, group=None, linked_to=None):
    from src.runtime import messages
    from src.runtime.subjects import normalize_subject, preview_subject
    origin = transport.node(root)
    if args.id is None:
        args.id = uuid4().hex
    target = transport.resolve(root, args.to) if args.to is not None else None
    author, identity_source = _actor(origin, args.from_client, args.from_session, as_device=args.as_device,
                                     profile=args.from_profile)
    received_at = None
    client, session, codex_home = args.client, args.session, args.codex_home
    claude_home = args.claude_home
    route = None
    if args.reply_to:
        route = messages.resolve_reply_route(root, args.reply_to, kind=args.kind, recipient=target)
        if not route["ok"]:
            # No blind fallback to a device inbox for a purported conversation reply.
            if route.get("error_code") == "REPLY_SOURCE_NOT_FOUND":
                route["error_message"] = "Check the original message ID in the receiving chat's xdev notice or inbox. Use msg reply with that ID."
                route["hint_zh"] = "在收到通知的原聊天核对通知或收件箱中的原信编号，再用 msg reply 原信编号 回复。"
            return {**route, "id": args.id, "inbox_status": "not_attempted",
                    "session_status": "not_attempted", "session_accepted": False}
        expected = route.get("original_recipient_identity")
        if expected and (author or route.get("original_envelope_version", 1) >= 2):
            if not messages.matches_participant(author, expected, root=root):
                return {"ok": False, "id": args.id, "status": "requires_sender_identity",
                        "error_code": "REPLY_SENDER_MISMATCH" if author else "REPLY_SENDER_REQUIRED",
                        "source_message_id": args.reply_to,
                        "error_message": ("Check msg whoami and reply from the chat the original letter addressed."
                                          if author else "Check msg whoami. Supply the receiving chat's verified --from-client and --from-session, and --from-profile if its address includes a profile."),
                        "hint_zh": ("请在原信指定的收件聊天中用 msg whoami 核对身份，再沿原信回复。"
                                    if author else "请先用 msg whoami 核对本聊天身份，填入已核实的发件客户端和会话编号。原地址含配置档时还须指定 --from-profile。"),
                        "inbox_status": "not_attempted", "session_accepted": False}
        if route.get("notify_endpoint"):
            endpoint = route["notify_endpoint"]
            if client is not None or session is not None:
                explicit_endpoint = messages.normalize_reply_endpoint({
                    "device": target or endpoint["device"], "client": client or endpoint["client"],
                    "session": session or endpoint["session"],
                    **({"codex_home": codex_home} if codex_home else {}),
                    **({"claude_home": claude_home} if claude_home else {}),
                })
                if any(explicit_endpoint[key] != endpoint[key] for key in ("client", "session")):
                    raise ValueError("Explicit target chat conflicts with the stored reply route")
            for key, explicit in (("codex_home", codex_home), ("claude_home", claude_home)):
                if explicit is not None and messages.profile_key(explicit) != messages.profile_key(endpoint.get(key)):
                    raise ValueError("Explicit target profile conflicts with the stored reply route")
            target, client, session = endpoint["device"], endpoint["client"], endpoint["session"]
            if endpoint.get("delivery") == "queue" and not (args.steer or args.idle_only):
                args.queue = True
            codex_home, claude_home = endpoint.get("codex_home"), endpoint.get("claude_home")
            received_at = route.get("return_endpoint")
        elif route["status"] == "tool_result":
            if client or session or codex_home or claude_home or args.steer or args.queue or args.idle_only:
                raise ValueError("A waiting caller receives replies through its original tool call")
            if args.transport == "nats":
                raise ValueError("A tool-result reply needs confirmed device delivery; use auto or ssh")
            target = route["target_device"]
            received_at = route["return_endpoint"]
        else:
            # Receipts deliberately do not wake a model, including when flags were supplied.
            if client is not None or session is not None or args.steer or args.queue or args.idle_only:
                raise ValueError("Receipt traffic cannot request an AI wake")
            original = messages.handle(root, "wait", {"id": args.reply_to, "timeout": 0}).get("message")
            if original is None:
                raise ValueError("Receipt source is not in this device's inbox")
            callback = original.get("reply_endpoint")
            receipt_target = callback["device"] if callback else original["from"]
            if target is not None and not transport.directory(root).same(target, receipt_target):
                raise ValueError("Receipt destination conflicts with its original message")
            target = receipt_target
    return_endpoint = _return_endpoint(root, args, origin, author, received_at=received_at)
    if args.kind == "receipt":
        return_endpoint = None
    if getattr(args, "legacy_group_callback", False):
        return_endpoint = _legacy_callback(args, return_endpoint, received_at)
    if target is None:
        raise ValueError("Provide --to or a --reply-to with a stored callback")
    target = transport.resolve(root, target)
    if args.transport == "auto" and target != origin:
        args.transport = transport.directory(root).mail_transport(target)
    if args.reply_to and args.kind == "message" and (args.transport in ("auto", "direct", *REPORT_CARRIERS) or
            transport.directory(root).rpc_profile(target) == "linux-mailbox"):
        # The legacy send --reply-to form has already resolved a local source and callback.
        args.kind = "reply"
    if return_endpoint:
        return_endpoint = {**return_endpoint, "device": transport.resolve(root, return_endpoint["device"])}
    idle_only = args.idle_only
    notify = client is not None or session is not None or codex_home is not None or claude_home is not None or args.steer or idle_only or args.queue
    spec, requested_mode, steer = None, None, False
    if notify:
        if client is None or session is None:
            raise ValueError("AI notification requires both --client and --session")
        from src.adapters import sessions
        spec = sessions.descriptor(client)
        requested_mode = select_delivery(spec, args.steer, args.queue, idle_only)
        steer = args.steer or (requested_mode == "send_now" and spec.get("native_send_now_flag") == "steer")
        sessions.validate(client, session, steer, idle_only, codex_home, claude_home)
        if requested_mode == "unsupported_requires_binding":
            return {"ok": False, "status": "requires_receiver_binding",
                    "error_code": "DELIVERY_MODE_UNSUPPORTED", "client": client, "session": session,
                    "host": target, "recipient_identity": _address(target, client, session, codex_home or claude_home),
                    "inbox_status": "not_attempted", "session_status": "not_attempted",
                    "current_turn_accepted": False, "session_accepted": False,
                    **contact.unsupported_mode_guidance(client, args.reply_to, args.id)}
        if args.transport == "nats":
            raise ValueError("For an addressed chat choose auto, direct, ssh, relay, sqs or github")
        if return_endpoint is None and not args.one_way:
            return {"ok": False, "status": "requires_return_binding", "error_code": "RETURN_ENDPOINT_REQUIRED",
                    "error_message": (("Check msg whoami. If the host cannot identify this chat, supply its verified --from-client and --from-session. "
                                       if author is None and not args.as_device else "") +
                                      "For a missing return route, supply --return-client and --return-session, use --wait-reply SECONDS on a first letter, or choose --one-way."),
                    "hint_zh": (("用 msg whoami 核对本聊天；宿主无法识别时，填入已核实的 --from-client 和 --from-session。"
                                 if author is None and not args.as_device else "") +
                                "缺回信地址时可指定 --return-client 与 --return-session，首封信可用 --wait-reply 限时等回信，单向告知可用 --one-way。"),
                    "id": args.id, "inbox_status": "not_attempted", "session_status": "not_attempted",
                    "session_accepted": False}
        if author is None and not args.as_device:
            return {"ok": False, "status": "requires_sender_identity", "error_code": "SENDER_SESSION_REQUIRED",
                    "id": args.id, "inbox_status": "not_attempted", "session_accepted": False,
                    "error_message": "Check msg whoami. Supply the verified --from-client and --from-session for this chat. A device program may use --as-device.",
                    "hint_zh": "用 msg whoami 核对本聊天的身份，填入已核实的 --from-client 和 --from-session 后使用同一封信的编号提交。"}
    if args.text is not None:
        raw = args.text
    elif args.text_file:
        raw = read_body_file(args.text_file)
    else:
        raw = sys.stdin.read(65537)
    if len(raw) > 65536:
        raise ValueError("Message text exceeds 65,536 characters. Send the file separately.")
    inherited_subject = (route or {}).get("original_subject")
    subject = normalize_subject(args.subject) if args.subject is not None else inherited_subject or preview_subject(raw)
    envelope = {"id": args.id, "from": origin, "to": target, "text": raw, "subject": subject, "envelope_version": 2,
                "sender_endpoint": author, "sender_identity_source": identity_source}
    if args.intent is not None:
        if args.kind == "receipt":
            raise ValueError("A receipt cannot request work or a reply.")
        envelope["communication_intent"] = args.intent
    if linked_to or args.reply_to:
        envelope["reply_to"] = linked_to or args.reply_to
    if args.kind != "message":
        envelope["kind"] = args.kind
    if return_endpoint is not None:
        envelope["reply_endpoint"] = return_endpoint
    recipient_endpoint = None
    if notify:
        recipient_endpoint = messages.normalize_reply_endpoint({
            "device": target, "client": client, "session": session,
            **({"delivery": "queue"} if args.queue else {}),
            **({"codex_home": codex_home} if codex_home else {}),
            **({"claude_home": claude_home} if claude_home else {}),
        })
        envelope["recipient_endpoint"] = recipient_endpoint
    destination = messages.normalize_participant(recipient_endpoint) if notify else (route or {}).get("recipient_identity")
    if destination:
        destination = {**destination, "device": transport.resolve(root, destination["device"])}
    envelope["recipient_identity"] = destination
    if group is None and route and route.get("group") and author and destination:
        from src.runtime.correspondence import address_key
        members = {address_key(p, root=root) for p in route["group"]["members"]}
        if address_key(author, root=root) in members and address_key(destination, root=root) in members:
            group = route["group"]
    if attachment is not None:
        envelope["letter_attachment"] = attachment
    if group is not None:
        envelope["group"] = group
    from src.runtime import mail_routes, outbox
    if (received_at and return_endpoint and not args.return_client and
            return_endpoint.get("client") != received_at["client"]):
        # Earlier ordinary replies from this same channel used its physical address.
        old = {k: v for k, v in received_at.items() if k != "delivery"}
        if args.return_queue:
            old["delivery"] = "queue"
        if outbox.matches_previous_callback(root, envelope, old):
            return_endpoint = envelope["reply_endpoint"] = {**old, "device": transport.resolve(root, old["device"])}
    if (return_endpoint and return_endpoint.get("client") and
            not (args.return_queue or args.return_codex_home or args.return_claude_home)):
        previous = _legacy_callback(args, return_endpoint, received_at)
        if previous != return_endpoint and outbox.matches_previous_callback(root, envelope, previous):
            return_endpoint = {**previous, "device": transport.resolve(root, previous["device"])}
            envelope["reply_endpoint"] = return_endpoint
    if attachment is not None or group is not None:
        if args.transport == "nats":
            raise ValueError("Use auto, direct, ssh, relay, sqs or github for a forwarded letter or discussion")
        frame = {"service": "msg", "action": "deliver", "payload": envelope}
        if len(json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > 1_000_000:
            raise ValueError("The complete letter exceeds the transport limit; send larger files separately")
    participants = {"sender_endpoint": author, "sender_identity_source": identity_source, "recipient_identity": destination,
                    "subject": subject, **_return_view(root, return_endpoint)}
    if return_endpoint and return_endpoint.get("delivery") == "queue":
        participants["return_delivery_mode"] = "queue"
    notification = None
    if notify:
        notification = {"id": envelope["id"], "client": client, "session": session}
        notification.update({k: v for k, v in (("codex_home", codex_home), ("claude_home", claude_home),
                                               ("steer", steer), ("idle_only", idle_only),
                                               ("force_queue", spec.get("force_queue_option") and args.queue)) if v})
    tool_reply = route is not None and route["status"] == "tool_result"
    routes = mail_routes.candidates(root, target, args.transport, delivery_report=args.delivery_report,
                                   legacy_mail=not (notify or tool_reply or attachment or group))
    if args.delivery_report and (args.kind == "receipt" or not all(r in REPORT_CARRIERS for r in routes)):
        raise ValueError("A delivery report requires a letter and a paired relay, sqs or github carrier")
    relayed = any(r in REPORT_CARRIERS for r in routes)
    if relayed and target == origin:
        raise ValueError("Use the local route to address another chat on this device")
    if target != origin:
        auto_receipt = bool(author and destination and not args.one_way and args.kind != "receipt" and tuple(routes) == ("github",))
        args.delivery_report = outbox.remember(root, envelope, delivery_report=args.delivery_report, automatic_report=auto_receipt)
    from src.runtime import mail_contact
    route_name = "local" if target == origin else routes[0]
    preflight = contact.observe(root, author, destination, route_name)
    mail_contact.before_send(root, envelope, args.intent)

    def submit(carrier, *, lookup=False):
        if carrier in REPORT_CARRIERS:
            adapter = _relay_carrier(carrier)
            operation = adapter.reconcile if lookup else adapter.publish
            sent = operation(root, envelope, notification if author else None, delivery_report=args.delivery_report)
            return {**sent, **participants, "host": target, "client": client, "session": session,
                    "reply_endpoint": return_endpoint, "recipient_endpoint": recipient_endpoint,
                    "delivery_report_requested": args.delivery_report,
                    "requested_delivery_mode": requested_mode, "session_status": "unconfirmed" if notify and author else "not_requested"}
        if carrier == "nats":
            result = _request(root, "msg", "publish", envelope)
            return {**result, **participants, "id": envelope["id"], "transport": "nats", "host": target}
        call = partial(_call, direct=True) if carrier == "direct" else _call
        channel = "local" if target == origin else "direct" if carrier == "direct" else "ssh"
        return _send_to_inbox(root, target, call, channel, envelope, participants, notification, spec,
                              requested_mode, steer, idle_only, return_endpoint, recipient_endpoint,
                              attachment, group, tool_reply)

    if target == origin:
        result = submit(routes[0])
    else:
        result = mail_routes.send(root, target, envelope["id"], routes, submit, reconcile=partial(submit, lookup=True))
    attempt = mail_contact.native_attempt(result)
    if attempt:
        # Stable codes and times survive the pending_wake cleanup below and are stored with the send.
        result = {**result, "native_attempt": attempt}
    mail_contact.after_send(root, envelope["id"], result)
    delivery = result.get("inbox_delivery", result)
    received_intent = (delivery.get("message") or {}).get("communication_intent")
    observed = None
    if destination and author and (result.get("route_reused") or result.get("inbox_status") == "duplicate"):
        command = {"op": "status", "actor": mail_contact.identity(root, author),
                   "target": mail_contact.identity(root, destination), "id": envelope["id"]}
        observed, _ = contact.status_checks(root, result.get("transport", route_name), command,
                                            automatic=args.transport == "auto")
    previous = outbox.status(root, envelope["id"], author, as_device=args.as_device)
    verdict, _ = contact.delivery_view(root, envelope["id"], author, destination, result, previous,
                                       observed, addressed=notify)
    if verdict["state"] in {"read", "replied", "withdrawn", "pending_wake"}:
        result = dict(result)
        result.update(ok=True, submission_status=result["status"], status=verdict["state"])
        # Keep the native error in its per-channel record and its codes in native_attempt. Its
        # remediation does not describe the aggregate outcome, and must not instruct the caller to resubmit.
        for field in ("error_code", "error_message", "next_action"):
            result.pop(field, None)
        if verdict["state"] == "pending_wake":
            result["next_action"] = contact.PENDING_WAKE_NEXT
            if target == origin:
                from src.runtime import wake_recovery
                result["recipient_wake"] = wake_recovery.schedule(root, envelope["id"], route="local") or {"state": "not_found"}
    if "receiver_check" in participants:
        # A reused carrier route can return an earlier receipt without invoking submit.
        result = {**result, "receiver_check": participants["receiver_check"]}
    return {**result, "delivery": verdict, "preflight": preflight, "communication_intent": args.intent,
            "intent_delivery": "unspecified" if args.intent is None else
                               "recipient_copy_confirmed" if received_intent == args.intent else "unverified"}


def _send_to_inbox(root, target, call, channel, envelope, participants, notification, spec, requested_mode,
                   steer, idle_only, return_endpoint, recipient_endpoint, attachment, group, tool_reply):
    client, session = (notification["client"], notification["session"]) if notification else (None, None)
    if notification is None:
        delivered = call(root, target, "msg", "deliver", envelope)
        if not _extensions_received(delivered, attachment, group, root):
            return {**participants, "ok": False, "id": envelope["id"], "host": target,
                    "status": "copy_unverified", "inbox_status": "unknown", "session_accepted": False}
        inbox = delivered.get("status") if delivered.get("ok") and delivered.get("status") in {"received", "duplicate"} else "unknown"
        return {**delivered, **participants, "id": envelope["id"], "host": target, "inbox_status": inbox,
                **({"return_channel": "tool_result", "caller_read": "unverified"} if tool_reply else {}),
                "transport": channel}
    try:
        delivered = call(root, target, "msg", "deliver", envelope)
    except ValueError as exc:
        delivered = _error(exc)
    except (OSError, RuntimeError) as exc:
        delivered = {**_error(exc), "outcome": "unknown"}
    if not _extensions_received(delivered, attachment, group, root):
        delivered = {"ok": False, "outcome": "unknown", "error_code": "LETTER_COPY_UNVERIFIED",
                     "error_message": "The destination did not confirm the complete letter. Inspect its original ID before retrying."}
    result = {"ok": False, **participants, "id": envelope["id"], "host": target,
              "transport": channel, "client": client,
              "session": session, "inbox_delivery": delivered, "model_status": "unverified",
              "reply_endpoint": return_endpoint, "recipient_endpoint": recipient_endpoint,
              "requested_delivery_mode": requested_mode,
              "delivery_mode": "idle_only" if idle_only else "steer" if steer else requested_mode}
    if not delivered.get("ok") or delivered.get("status") not in {"received", "duplicate"}:
        stage = "unknown" if delivered.get("outcome") == "unknown" else "failed"
        return {**result, "status": "inbox_" + stage, "inbox_status": stage,
                "session_status": "not_attempted", "session_accepted": False,
                "session_notification": {"status": "not_attempted"},
                "error_code": delivered.get("error_code", "INBOX_DELIVERY_UNVERIFIED"),
                "error_message": delivered.get("error_message", "Target inbox delivery was not confirmed")}
    result["inbox_status"] = delivered["status"]
    try:
        admitted = call(root, target, "ai", "notify", notification, 75)
    except ValueError as exc:
        admitted = _error(exc)
    except (OSError, RuntimeError) as exc:
        admitted = {**_error(exc), "outcome": "unknown"}
    result["session_notification"] = admitted
    recovery = admitted.get("wake_recovery")
    if (isinstance(recovery, dict) and type(recovery.get("scheduled")) is bool
            and recovery.get("worker") in {"started", "running", "no_work", "start_failed", "unconfirmed"}):
        result["wake_recovery"] = {"scheduled": recovery["scheduled"], "worker": recovery["worker"]}
    result["delivery_mode"] = admitted.get("delivery_mode", result["delivery_mode"])
    delivery_receipt = acceptance(admitted, requested_mode, spec)
    result["delivery_receipt"] = delivery_receipt
    result["current_turn_accepted"] = delivery_receipt["current_turn"]
    if delivery_receipt["scope"] == "original_session":
        return {**result, "ok": requested_mode == "queue", "status": "original_session_accepted",
                "session_status": "accepted_placement_unknown", "session_accepted": True}
    accepted = delivery_receipt["scope"] in {"current_turn", "next_turn"}
    if accepted and requested_mode == "send_now" and not delivery_receipt["current_turn"]:
        return {**result, "status": "session_requires_promotion", "session_status": "queued_not_current",
                "session_accepted": True, "error_code": "SESSION_CURRENT_TURN_NOT_ACCEPTED",
                "next_action": "Promote the existing native queue item; do not submit another copy. Queue acceptance did not satisfy immediate delivery."}
    if accepted:
        return {**result, "ok": True, "status": "session_accepted", "session_status": "accepted",
                "session_accepted": True}
    if admitted.get("outcome") == "unknown" or admitted.get("status") == "unknown":
        stage = "unknown"
    elif admitted.get("status") == "deferred_in_inbox":
        stage = "deferred"
    elif admitted.get("status") == "requires_activation":
        return {**result, "status": "session_requires_activation", "session_status": "requires_activation",
                "session_accepted": False, "requires_activation": True,
                "gui_required": admitted.get("gui_required", False),
                "error_code": admitted.get("error_code", "AI_SESSION_REQUIRES_ACTIVATION"),
                "next_action": admitted.get("next_action", "Activate the exact original chat using its native client")}
    elif admitted.get("status") in {"promotion_required", "requires_receiver_binding"}:
        return {**result, "status": "session_" + admitted["status"],
                "session_status": admitted["status"], "session_accepted": admitted.get("original_accepted", False),
                "error_code": admitted.get("error_code", "AI_RECEIVER_BINDING_REQUIRED"),
                "next_action": admitted.get("next_action", "Check or promote the exact existing native item; do not resubmit another copy.")}
    elif admitted.get("ok") is True:
        stage = "unknown"
    else:
        stage = "failed"
    return {**result, "status": "session_" + stage, "session_status": stage,
            "session_accepted": None if stage == "unknown" else False,
            "error_code": admitted.get("error_code", "AI_NOTIFICATION_UNVERIFIED"),
            "error_message": admitted.get("error_message", "Message is in the target inbox; AI session acceptance was not confirmed")}


def _parse_and_run(root, argv, *, parser=None):
    if argv[:1] == ["file"]:
        from src.file_layer import xdev_file
        return xdev_file.main(argv[1:], root=root)
    parser = parser or _parser()
    args = parser.parse_args(argv)
    if args.service == "help":
        from src.adapters.inprocess_cli import help_text
        from src.runtime.cli_result import collecting
        guide = help_text(args.topic, args.operation, local_mail_input=not collecting())
        if collecting():
            return _emit({"ok": True, "help": guide})
        print(guide)
        return 0
    if args.service == "recipe":
        from src.adapters import recipes
        from src.runtime.cli_result import collecting
        if collecting() and args.action not in ("list", "scopes"):
            raise ValueError("Changing learned preferences requires the receiving device's local CLI")
        if args.action == "scopes":
            if args.label is not None or args.scope is not None:
                raise ValueError("Use scopes with an optional client filter and --after-id cursor")
            return _emit(recipes.list_scopes(root, client=args.client, after_id=args.after_id or 0))
        if not args.client or args.after_id is not None:
            raise ValueError("Select one client with --client; --after-id applies to scopes only")
        if (args.action == "list") != (args.label is None):
            raise ValueError("Use list without a label. For a change, use the exact name shown by list")
        spec = sessions.descriptor(args.client)
        scope = args.scope if args.scope is not None else spec.get("recipe_scope")
        if not scope:
            raise ValueError("This adapter has no default learning scope. Use recipe scopes for stored scopes")
        baseline = spec.get("recipe_baseline") if scope == spec.get("recipe_scope") else None
        return _emit(recipes.manage(root, args.client, scope=scope, baseline=baseline, action=args.action, label=args.label))
    recipe_history_unavailable = False
    if args.service == "ai" and args.check:
        if (not args.client or not args.session or args.id or args.recipe_policy or args.steer or args.idle_only):
            raise ValueError("Check one local receiver using --client and --session, with an optional matching profile")
        session = sessions.canonical_session(args.client, args.session)
        spec = sessions.descriptor(args.client)
        profile = spec.get("profile_field")
        if any(value is not None and key != profile for key, value in
               (("codex_home", args.codex_home), ("claude_home", args.claude_home))):
            raise ValueError("This receiver does not use the selected profile option")
        endpoint = _address(transport.node(root), args.client, session, getattr(args, profile) if profile else None)
        endpoint["client"] = args.client
        if args.queue:
            endpoint["delivery"] = "queue"
        readiness = _return_readiness(root, endpoint, refresh=True)
        check = _describe_receiver(root, args.client, session, readiness)
        return _emit({"ok": True, "status": check["observation"], "client": args.client,
                      "session": session, "receiver_check": check, "model_calls": 0})
    if args.service == "ai" and args.recipe_policy:
        from src.runtime.cli_result import collecting
        if collecting() or args.discover or args.capabilities or args.register:
            raise ValueError("Recipe policy selection is available only for an addressed letter in the receiving device's local CLI")
        if (not (args.id and args.client and args.session) or args.queue or args.steer or args.idle_only
                or args.codex_home is not None or args.claude_home is not None):
            raise ValueError("Supply the original ID, client and session; the recipe recheck preserves the original delivery mode")
        if not sessions.descriptor(args.client).get("recipe_policies"):
            raise ValueError("This adapter does not support local recipe selection")
        from src.runtime import messages
        item = messages.handle(root, "wait", {"id": args.id, "timeout": 0}).get("message") or {}
        endpoint = item.get("recipient_endpoint") or {}
        if (item.get("envelope_version") != 2 or item.get("recipient_endpoint_source") != "envelope"
                or not item.get("recipient_identity") or item.get("withdrawn_at") or item.get("content_archived")
                or item.get("kind") == "receipt"
                or not transport.directory(root).same(endpoint.get("device"), transport.node(root))
                or endpoint.get("client") != args.client
                or endpoint.get("session") != sessions.canonical_session(args.client, args.session)):
            raise ValueError("Recipe selection requires the exact addressed chat and existing local inbox letter")
        args.session = endpoint["session"]
        args.codex_home, args.claude_home = (endpoint.get(key) for key in ("codex_home", "claude_home"))
        args.queue = endpoint.get("delivery") == "queue"
        scope = sessions.descriptor(args.client).get("recipe_scope")
        if scope and not (args.codex_home or args.claude_home):
            from src.adapters import recipes
            choice = recipes.apply_confirmed(root, args.client, args.session, args.id,
                                             scope=scope, policy=args.recipe_policy)
            if choice is not None and choice.get("recipe_state") == "history_unavailable":
                recipe_history_unavailable = True
            elif choice is not None:
                return _emit({"ok": True, "status": "existing_admission_checked", "id": args.id,
                              "recipe": choice, "host_submissions": 0})
    if (args.service in {"ai", "msg"} and getattr(args, "action", None) != "whoami"
            and (root / "state/wake-recovery.sqlite3").is_file()):
        from src.runtime import wake_worker
        wake_worker.resume(root)
    if args.service == "msg" and args.action == "send":
        if args.forward_of is not None:
            args.action, args.message_id = "forward", args.forward_of
        elif args.quote is not None or args.excerpt_only:
            raise ValueError("A quotation requires forward ID or send --forward-of ID")
        elif args.text is None and args.text_file is None and not args.stdin:
            parser.error("Supply --text, --text-file or --stdin")
    if args.service == "msg" and args.action == "reply":
        if args.text is None:
            # Resolve the body once so the automatic ID and the delivered bytes agree.
            args.text = read_body_file(args.text_file, newline="")
            if len(args.text) > 65536:
                raise ValueError("Message text exceeds 65,536 characters. Send the file separately.")
        audience = args.audience
        expanded = ["msg", "send", "--kind", "reply", "--reply-to", args.message_id, "--text=" + args.text]
        if args.id is None:
            from src.runtime import messages
            from src.runtime.correspondence import device_key
            origin = transport.node(root)
            author, _ = _actor(origin, args.from_client, args.from_session, profile=args.from_profile)
            canonical = {k: messages.profile_key(v) if k in {"codex_home", "claude_home"} else v
                         for k, v in (author or {}).items()}
            if canonical:
                canonical["device"] = device_key(canonical["device"], root)
            parts = [device_key(origin, root), canonical, args.message_id, args.text]
            if audience != "callback":
                parts.append(audience)
            if args.subject is not None:
                parts.append(args.subject)
            if args.intent is not None:
                parts.append({"communication_intent": args.intent})
            key = json.dumps(parts, sort_keys=True,
                             ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            args.id = "reply-" + hashlib.sha256(key).hexdigest()
        for field in ("id", "from_client", "from_session", "from_profile", "subject", "transport", "intent",
                      "return_host", "return_client", "return_session", "return_codex_home", "return_claude_home"):
            value = getattr(args, field)
            if value is not None:
                expanded.extend(["--" + field.replace("_", "-"), value])
        if args.delivery_report:
            expanded.append("--delivery-report")
        for mode in ("steer", "queue", "idle_only", "return_queue", "one_way"):
            if getattr(args, mode):
                expanded.append("--" + mode.replace("_", "-"))
        args = parser.parse_args(expanded)
        args.audience = audience
    if args.service == "msg" and args.action == "read":
        args.action = "receipt"
    # CLI executors carry their own host context. Shared MCP servers must use
    # the per-call context established by xdev_msg instead of process env.
    from src.runtime.cli_result import collecting
    passive = args.service == "who" or getattr(args, "discover", False) or (args.service == "msg" and args.action in {"events", "host-events"})
    if args.service != "surface" and not passive and not collecting() and os.environ.get("CODEX_THREAD_ID"):
        _register_caller(root)
    values = vars(args).copy()
    service = values.pop("service")
    host = values.pop("host", "local")
    if service == "surface":
        from src.runtime import surfaces
        action = values.pop("action")
        result = _call(root, host, service, action, {k: v for k, v in values.items() if v is not None})
        result = surfaces.guide(result, action, args.provider, host, values.get("target"))
    elif service == "who":
        result = _call(root, host, "system", "who", {})
        result.pop("receiver_check", None)
        # The selected host identifies a device. Only the actual caller identifies our chat.
        try:
            endpoint, _ = _actor(transport.node(root))
        except ValueError:
            endpoint = None
        if endpoint:
            check = _return_view(root, endpoint).get("receiver_check")
            if check:
                result["receiver_check"] = check
        if result.get("ok") and host != "local" and not transport.directory(root).same(host, result["device"]):
            raise ValueError("The peer reported a different device name; check both address mappings")
    elif service == "exec":
        if not 0 < args.timeout <= 300:
            raise ValueError("Invalid timeout")
        result = _call(root, host, service, "run", _args(values), args.timeout + 15)
    elif service == "job":
        action = values.pop("action")
        if action == "start":
            values["id"] = args.id or uuid4().hex
            _args(values)
        result = _call(root, host, service, action, values)
        result.setdefault("id", values["id"])
    elif service == "msg" and args.action in contact.ACTIONS:
        result = contact.handle(root, args)
    elif service == "msg" and args.action == "events":
        result = _relay_carrier(args.transport).events(root, after=args.after, limit=args.limit)
    elif service == "msg" and args.action == "host-events":
        if collecting() or sys.stdin is None or sys.stdout is None or sys.stdin.isatty() or sys.stdout.isatty():
            raise ValueError("Start host-events from your local host plugin with private input and output pipes")
        from src.adapters.mail_arrival_stdio import serve
        serve(root, args.peer, args.client, args.session, sys.stdin, sys.stdout, profile=args.profile)
        return 0
    elif service == "msg" and args.action == "listen":
        if args.follow and args.transport == "nats":
            raise ValueError("--follow requires a relay, sqs or github listener")
        if args.transport in REPORT_CARRIERS:
            carrier = _relay_carrier(args.transport)
            if args.follow:
                if collecting():
                    raise ValueError("Run the continuous listener from the device service or terminal")
                try:
                    carrier.follow(root, _emit, limit=args.limit, timeout=args.timeout)
                except KeyboardInterrupt:
                    pass
                result = {"ok": True, "status": "stopped", "transport": args.transport}
            else:
                result = carrier.listen(root, limit=args.limit, timeout=args.timeout)
        else:
            result = _request(root, "msg", "listen", {"limit": args.limit, "timeout": args.timeout})
    elif service == "msg" and args.action == "whoami":
        origin = transport.node(root)
        endpoint, source = _actor(origin)
        result = {"ok": True, "device": origin, "sender_endpoint": endpoint,
                  "sender_identity_source": source, "status": "identified" if endpoint else "device_only",
                  **_return_view(root, endpoint)}
    elif service == "msg" and args.action in {"send", "forward"}:
        from src.cli import letters
        if args.action == "forward" or args.also or args.also_profile or getattr(args, "audience", "callback") != "callback":
            result = letters.deliver(root, args)
        else:
            result = _send(root, args)
        if args.wait_reply is not None and (result.get("ok") or result.get("inbox_status") in
                                            {"received", "duplicate", "unknown"}):
            from src.runtime import messages
            query = {"reply_to": args.id, "from": result["host"], "substantive_only": True,
                     "timeout": args.wait_reply, "exact_profiles": True}
            if result.get("recipient_identity"):
                query["sender_endpoint"] = result["recipient_identity"]
            if result.get("sender_endpoint"):
                query["recipient_endpoint"] = result["sender_endpoint"]
            waited = messages.handle(root, "wait", query)
            result["reply_wait"] = {"status": waited["status"], "request_id": args.id,
                                    "from": query["from"], "message": waited["message"]}
            if waited["message"] is not None:
                # The response completes this exchange even if native push is
                # still unverified. Preserve the original admission evidence.
                result.update(ok=True, submission_status=result["status"], status="reply_received")
                from src.runtime.delivery_status import summarize
                result["delivery"] = summarize(result, linked_reply=waited["message"])
            if waited["message"] is None:
                result["reply_wait"]["resume_args"] = ["msg", "wait", "--reply-to", args.id,
                                                       "--from", query["from"], "--substantive-only"]
                resume = result["reply_wait"]["resume_args"]
                for field, prefix in (("sender_endpoint", "from"), ("recipient_endpoint", "to")):
                    if field in query:
                        endpoint = query[field]
                        resume.extend(["--" + prefix + "-client", endpoint["client"],
                                       "--" + prefix + "-session", endpoint["session"]])
                        profile = endpoint.get("codex_home") or endpoint.get("claude_home")
                        if profile:
                            resume.extend(["--" + prefix + "-profile", profile])
                if "recipient_endpoint" not in query:
                    resume.append("--device-inbox")
    elif service == "msg" and args.action == "bind":
        from src.runtime import messages
        origin = transport.node(root)
        endpoint = {"device": transport.resolve(root, args.return_host),
                    "client": args.return_client, "session": args.return_session}
        if args.return_queue:
            endpoint["delivery"] = "queue"
        endpoint.update({key: value for key, value in (
            ("codex_home", args.return_codex_home), ("claude_home", args.return_claude_home)) if value is not None})
        recipient = None
        if args.client is not None or args.session is not None:
            recipient = {"device": origin, "client": args.client, "session": args.session}
            recipient.update({key: value for key, value in (
                ("codex_home", args.codex_home), ("claude_home", args.claude_home)) if value is not None})
        elif args.codex_home or args.claude_home:
            raise ValueError("Recipient profile requires --client and --session")
        result = messages.bind_reply_endpoint(root, args.id, endpoint, recipient_endpoint=recipient,
                                              queue_default=not args.return_queue and _queue_only(args.return_client))
    elif service == "ai":
        if args.register:
            if args.id or args.capabilities or args.codex_home or args.claude_home or args.steer or args.idle_only or args.queue:
                raise ValueError("Receiver registration cannot be combined with delivery")
            from src.adapters import caller_context
            caller = caller_context.current()
            own_thread = caller["session"] if caller["status"] == "ready" else os.environ.get("CODEX_THREAD_ID")
            if args.session is not None and args.session != own_thread:
                raise ValueError("Registration is only for this executor's own chat")
            result = _register_caller(root)
        elif args.discover:
            if args.id or args.codex_home or args.claude_home or args.steer or args.idle_only or args.queue:
                raise ValueError("Discovery accepts only optional --client and --session filters")
            result = sessions.discover(root, client=args.client, session=args.session)
        elif args.capabilities:
            if args.id or args.session or args.codex_home or args.claude_home or args.steer or args.idle_only or args.queue:
                raise ValueError("Capabilities is read-only; do not combine it with a notification")
            result = sessions.capabilities(root)
        else:
            if not args.id or not args.session:
                raise ValueError("AI notification requires --session and a local inbox message ID")
            args.client = args.client or "opencode"
            spec = sessions.descriptor(args.client)
            requested_mode = select_delivery(spec, args.steer, args.queue, args.idle_only)
            steer = args.steer or (requested_mode == "send_now" and spec.get("native_send_now_flag") == "steer")
            sessions.validate(args.client, args.session, steer, args.idle_only, args.codex_home, args.claude_home)
            if requested_mode == "unsupported_requires_binding":
                result = {"ok": False, "status": "requires_receiver_binding",
                          "client": args.client, "session": args.session, "id": args.id,
                          "error_code": "DELIVERY_MODE_UNSUPPORTED", "session_accepted": False,
                          "current_turn_accepted": False, "requested_delivery_mode": requested_mode,
                          "delivery_receipt": acceptance({}, requested_mode, spec),
                          "next_action": "Bind a receiver advertising immediate admission, or explicitly request a supported queue mode."}
            else:
                from src.runtime import session_relay
                notice = {"id": args.id, "session": args.session, "client": args.client}
                notice.update({k: v for k, v in (("steer", steer), ("idle_only", args.idle_only),
                              ("codex_home", args.codex_home), ("claude_home", args.claude_home),
                              ("force_queue", spec.get("force_queue_option") and args.queue)) if v})
                if args.recipe_policy:
                    from src.adapters.recipe_guidance import local_choice
                    with local_choice(args.client, args.session, args.id, args.recipe_policy):
                        native = session_relay.notify_local(root, notice, selected_mode=requested_mode)
                    if recipe_history_unavailable:
                        native = {**native, "recipe_state": "history_unavailable"}
                else:
                    native = session_relay.notify_local(root, notice, selected_mode=requested_mode)
                delivery_receipt = acceptance(native, requested_mode, spec)
                scope = delivery_receipt["scope"]
                result = {**native, "requested_delivery_mode": requested_mode,
                          "delivery_receipt": delivery_receipt, "current_turn_accepted": delivery_receipt["current_turn"],
                          "session_accepted": scope in {"current_turn", "next_turn", "original_session"}}
                if scope == "next_turn" and requested_mode == "send_now":
                    result.update(ok=False, status="promotion_required", native_status=native.get("status"),
                                  error_code="SESSION_CURRENT_TURN_NOT_ACCEPTED",
                                  next_action="Promote the existing native queue item; do not submit another copy. Queue acceptance did not satisfy immediate delivery.")
                elif scope == "original_session":
                    result.update(ok=requested_mode == "queue", status="original_session_accepted",
                                  session_status="accepted_placement_unknown")
                elif scope not in {"current_turn", "next_turn"}:
                    if not (native.get("ok") is True and native.get("status") == "receipt_suppressed") and native.get("ok") is not False:
                        result.update(ok=False, outcome="unknown", native_status=native.get("status"),
                                      status="input_surface_accepted" if scope == "surface" else "unknown",
                                      error_code="AI_ADMISSION_EVIDENCE_UNVERIFIED")
    else:
        action = values.pop("action")
        if action in {"inbox", "list", "wait", "receipt"}:
            origin = transport.node(root)
            destination = transport.resolve(root, host)
            actor, _ = _actor(origin, values.pop("as_client"), values.pop("as_session"),
                              profile=values.pop("as_profile"))
            if action == "receipt":
                values["reader_endpoint"] = actor
            else:
                wide = values.pop("device_inbox")
                sender = values.get("sender")
                client, session = values.pop("from_client"), values.pop("from_session")
                if (client or session) and not sender:
                    raise ValueError("Filter an author using --from DEVICE --from-client CLIENT --from-session ID")
                values["sender_endpoint"] = _address(transport.resolve(root, sender) if sender else None, client, session,
                                                     values.pop("from_profile"))
                recipient = _address(destination, values.pop("to_client"), values.pop("to_session"),
                                     values.pop("to_profile"))
                if values.get("inbox_wait") is not None and (wide or destination != origin):
                    raise ValueError("Inbox waiting requires one local recipient chat")
                if wide and recipient:
                    raise ValueError("Choose a device-wide inbox or a specific recipient")
                if not wide and not recipient:
                    recipient = actor if destination == origin else None
                    if not recipient and (actor or collecting() or values.get("inbox_wait") is not None) and not values.get("id"):
                        return _emit({"ok": False, "status": "requires_reader_identity",
                                      "error_code": "INBOX_SCOPE_REQUIRED",
                                      "error_message": "Select the recipient with --to-client and --to-session, identify your local chat, or explicitly request --device-inbox."})
                values["recipient_endpoint"] = recipient
                values["exact_profiles"] = True
        if "sender" in values:
            values["from"] = values.pop("sender")
            if values["from"]:
                values["from"] = transport.resolve(root, values["from"])
        values = {key: value for key, value in values.items() if value is not None}
        if action == "wait" and not 0 <= args.timeout <= 600:
            raise ValueError("Wait must be within 0 to 600 seconds")
        if "inbox_wait" in values:
            from src.runtime import messages
            values["timeout"] = values.pop("inbox_wait")
            result = messages.wait_inbox(root, values)
        else:
            wait_limit = 15 + args.timeout if action == "wait" else 60
            result = _call(root, host, service, "list" if action in {"inbox", "list"} else action,
                           values, wait_limit)
        if action == "receipt" and result.get("message") and result.get("ok"):
            from src.cli.letters import reply_choices
            result["reply_choices"] = reply_choices(result["message"], root=root)
            if result["message"].get("kind") != "receipt":
                result["forward_via"] = {"action": "send", "source_arguments": ["--forward-of", result["message"]["id"]]}
    result.setdefault("host", transport.resolve(root, host))
    if service == "msg":
        from src.runtime import messages
        result = messages.display_addresses(root, result)
        if args.action in {"send", "forward", "status"}:
            contact.guide(result, args)
    return _emit(result)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["_wake-scheduled"]:
        if len(argv) != 1:
            return 2
        # A scheduled pythonw process has no console. Only the installed launcher
        # selects the root; the task accepts no letter, session, or program arguments.
        from src.runtime import wake_worker
        try:
            wake_worker._scheduled(transport.home())
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            if sys.stderr is not None:
                print(str(exc), file=sys.stderr)
            return 1
        return 0
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdin.reconfigure(encoding="utf-8")
    if argv == ["mcp"]:
        from src.adapters import mcp_stdio
        try:
            from src.runtime import wake_worker
            wake_worker.resume(transport.home())
            mcp_stdio.run()
        except (OSError, RuntimeError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        return 0
    try:
        root = transport.home()
        if argv[:2] == ["msg", "host-events"]:
            # A host subscription outlives individual calls and their routing snapshots.
            return _parse_and_run(root, argv)
        with transport.routing_snapshot(root):
            if len(argv) == 2 and argv[0] == "_rpc_mail":
                return _serve_one(root, mailbox_sender=argv[1])
            return _serve_one(root) if argv == ["_rpc"] else _parse_and_run(root, argv)
    except (OSError, ValueError, RuntimeError) as exc:
        return _emit(_error(exc))


if __name__ == "__main__":
    raise SystemExit(main())
