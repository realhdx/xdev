"""Local CLI choices and bounded, data-only feedback for addressed letters."""

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import re


_LOCAL_CHOICE = ContextVar("xdev_local_recipe_choice", default=None)
POLICIES = ("candidate", "temporary", "permanent")
_REASONS = {
    "receiver_not_registered": "Check that the original chat has enabled its documented receiver in the selected profile.",
    "host_contract_changed": "Check which documented receiver contract the running host advertises.",
    "placement_not_supported": "Compare the requested delivery mode with the modes the original chat accepts.",
    "exact_receipt_pending": "Check the original message ID for a host receipt. A pending write may already have reached the chat.",
    "profile_unverified": "Verify the receiver belongs to the selected profile and the exact original chat.",
    "recipe_policy_unverified": "Inspect the receiving device's local recipe status and recovery guidance, then check the original letter ID.",
    "unclassified_receiver": "Compare the observed stage with the host's documented receiver settings and its last successful check.",
}
_RESUMABLE = {"receiver_not_registered", "host_contract_changed", "profile_unverified", "recipe_policy_unverified"}
_PUBLIC_LABELS = {"active-sidecar", "exact-grant", "known-outcome", "legacy-trace-v1", "missing-binding",
                  "official-channel-v1", "receipt-pending", "trace-immediate-v1", "trace-deferred-v1",
                  "unknown", "unverified", "unverified-live-version"}
_PUBLIC_FACTS = {
    "host_process": {"seen_by_receiver", "answered_inspection", "answered_submission", "answered_activity_check"},
    "host_version": set(),
    "registration": {"file_present", "file_absent", "live_record", "missing_exact_registration",
                     "checked_on_delivery", "unlisted_in_live_receiver", "no_current_registration_confirmed",
                     "recent_bridge_record", "local_record_present", "no_local_record"},
    "protocol": {"xdev.antigravity.native-sidecar.v1", "xdev.official-channel.v1",
                 "xdev.workbuddy-bridge.v1", "xdev.dsh-bridge.v1", "opencode.session.active"},
    "session_trace": {"matching_notice_unconfirmed", "original_trace_present", "multiple_original_traces",
                      "listed_active"},
}


def numeric_version(value, *, local=False):
    # Remote diagnostics can carry a canonical three-component release only.
    # A local PE version may have a fourth component. Never forward an arbitrary
    # string, IPv4 address, binary path, suffix, or out-of-range value.
    count = "{1,3}" if local else "{2}"
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5})" + count, value):
        return None
    numbers = [int(part) for part in value.split(".")]
    if any(number > 65535 for number in numbers) or ".".join(map(str, numbers)) != value:
        return None
    return value


def _public_facts(value):
    if not isinstance(value, dict):
        return {}
    facts = {key: value[key] for key, allowed in _PUBLIC_FACTS.items()
             if isinstance(value.get(key), str) and value[key] in allowed}
    version = numeric_version(value.get("host_version"))
    if version:
        facts["host_version"] = version
    return facts
_OBSERVATIONS = {
    "receiver_not_registered": ("registration", "unavailable"),
    "host_contract_changed": ("compatibility", "mismatch"),
    "placement_not_supported": ("delivery_mode", "unsupported"),
    "exact_receipt_pending": ("admission", "unconfirmed"),
    "profile_unverified": ("profile", "unconfirmed"),
    "profile_channel_retired": ("local_policy", "route_retired"),
    "recipe_policy_unverified": ("local_policy", "unconfirmed"),
    "unclassified_receiver": ("receiver", "unknown"),
}
_READINESS_REASONS = {
    "no_live_registration": "receiver_not_registered", "requires_activation": "receiver_not_registered",
    "no_host_receiver": "receiver_not_registered", "live_registration_unverified_version": "host_contract_changed",
    "requires_receiver_binding": "receiver_not_registered", "session_offline": "receiver_not_registered",
    "profile_seen_use_official_channel": "placement_not_supported",
    "original_chat_out_of_scope": "profile_unverified",
    "receiver_root_unverified": "profile_unverified", "profile_probe_unavailable": "profile_unverified",
}


def basic_check(client, session, detail, *, side="local", root=None):
    """Summarize one identified receiver's own observations; remote strings never become instructions."""
    if side not in {"local", "recipient"}:
        raise ValueError("Unknown receiver check side")
    detail = detail if isinstance(detail, dict) else {}
    state, status, reason = (v if isinstance(v, str) else "" for v in
                             (detail.get("state"), detail.get("status"), detail.get("reason")))
    registered = state == "ready" or status in {"receiver_registered", "ready", "registered"}
    if registered:
        stage, observation = "registration", "ready_to_attempt"
    elif status == "host_resolves_on_delivery":
        stage, observation = "registration", "address_checked_on_delivery"
    elif client == "claude" and reason == "profile_seen_use_official_channel" and detail.get("queue_registration") == "missing":
        stage, observation = "registration", "unavailable"
    else:
        code = reason if reason in _OBSERVATIONS else _READINESS_REASONS.get(reason) or _READINESS_REASONS.get(status)
        stage, observation = _OBSERVATIONS.get(code, ("receiver", "unknown"))
    check = {"side": side, "stage": stage, "observation": observation,
             "check_args": ["ai", "--check", "--client", client, "--session", session]}
    # These are observations, not a guessed application inventory. Only facts from
    # the selected receiver can fill an unknown. Private file names never leave it.
    facts = dict.fromkeys(_PUBLIC_FACTS, "unobserved")
    if root is not None and client == "antigravity":
        binding = Path(root) / "state" / "antigravity-native" / "binding.json"
        try:
            facts["registration"] = "file_present" if binding.is_file() else "file_absent"
        except OSError:
            pass
    if reason in {"live_registration_unverified_version", "host_contract_changed", "profile_seen_use_official_channel"} and client == "claude":
        facts["host_process"] = "seen_by_receiver"
        facts["registration"] = "live_record"
    if client == "antigravity" and (registered or reason == "exact_receipt_pending"):
        facts.update(host_process="answered_inspection" if registered else "answered_submission",
                     protocol="xdev.antigravity.native-sidecar.v1")
        if reason == "exact_receipt_pending":
            facts["session_trace"] = "matching_notice_unconfirmed"
    if client == "dsh":
        error = detail.get("error_code")
        if registered or status == "host_resolves_on_delivery" or error == "DSH_SESSION_NOT_BOUND":
            facts.update(host_process="seen_by_receiver", protocol="xdev.dsh-bridge.v1",
                         registration=("live_record" if registered else
                                       "checked_on_delivery" if status == "host_resolves_on_delivery"
                                       else "unlisted_in_live_receiver"))
        elif error == "DSH_RECEIVER_NOT_LOADED":
            facts["registration"] = "missing_exact_registration"
    if client == "claude" and reason in ("session_offline", "ambiguous_original_trace"):
        facts["session_trace"] = "original_trace_present" if reason == "session_offline" else "multiple_original_traces"
    if client in ("claude", "claude-channel", "codebuddy-channel"):
        if detail.get("placement") == "queue" or detail.get("queue_registration") == "registered":
            facts.update(host_process="seen_by_receiver", registration="live_record", protocol="xdev.official-channel.v1")
        elif client.endswith("-channel") and reason == "no_live_registration":
            facts["registration"] = "missing_exact_registration"
    version = numeric_version(detail.get("host_version"), local=True)
    if version:
        facts["host_version"] = version
        if client == "claude" and registered:
            facts.update(host_process="seen_by_receiver", registration="live_record")
    check["observations"] = facts
    if reason == "recipe_policy_unverified":
        check["inspect"] = [_REASONS[reason]]
    elif client == "claude" and reason == "profile_seen_use_official_channel":
        check["inspect"] = [
            "The host registered this chat. Check its official Channels receiver and the requested delivery mode.",
            "If queued delivery fits the task, verify the receiver and recheck the original letter ID.",
        ]
    elif not registered and observation != "address_checked_on_delivery":
        check["inspect"] = [
            "On the receiving device, open the documented receiver settings for this profile and chat.",
            "Compare the advertised delivery modes and the last confirmed host receipt. Keep credentials and other chats private.",
            "Recheck this address after a change. Follow the original letter ID before considering another submission.",
        ]
    return check


@contextmanager
def local_choice(client, session, identifier, policy):
    if policy not in POLICIES:
        raise ValueError("Unknown local recipe policy")
    token = _LOCAL_CHOICE.set((client, session, identifier, policy))
    try:
        yield
    finally:
        _LOCAL_CHOICE.reset(token)


def policy_for(client, session, identifier):
    choice = _LOCAL_CHOICE.get()
    return choice[3] if choice and choice[:3] == (client, session, identifier) else "candidate"


def feedback(client, session, identifier, expected, observed, reason, *, can_retry=False, root=None,
             observations=None, alternate_route=None):
    """The caller supplies static recipe labels. Arguments are never a shell string.

    alternate_route="file_hook_queue" (P1): the chat's profile has the xdev file hook, so never claim that no
    alternate receiver exists; name the queued hook route instead.
    """
    checklist = _REASONS.get(reason)
    if checklist is None:
        raise ValueError("Unknown recipe diagnostic")
    resumable = can_retry is True and reason in _RESUMABLE
    result = {
        "reason": reason, "can_retry_after_check": resumable,
        "drift_diff": {key: value if isinstance(value, str) and value in _PUBLIC_LABELS else "unreported"
                       for key, value in (("expected", expected), ("observed", observed))},
        "inspection_checklist": [checklist, "Verify the existing grant, exact chat and delivery mode on the receiving device.",
                                 "Use only a registered receiver. Keep credentials and private host data on that device."],
        "permanence_criteria": {"temporary": "This chat alone, for a limited time.",
                                "candidate": "Learn from distinct confirmed deliveries across chats or receiver instances.",
                                "permanent": "A locally confirmed installation-wide change; exact host admission is required."},
    }
    if reason == "recipe_policy_unverified":
        result["inspection_checklist"] = [checklist]
        result.pop("permanence_criteria")
    elif resumable:
        result["receiver_cli_args"] = ["ai", "--client", client, "--session", session,
                                       "--recipe-policy", "candidate", "--", identifier]
    result["receiver_check"] = basic_check(client, session, {"reason": reason}, side="recipient", root=root)
    result["receiver_check"]["observations"].update(_public_facts(observations))
    if client == "claude":
        if alternate_route == "file_hook_queue":
            result["alternate_route"] = "file_hook_queue"  # R06: kept when the sender rebuilds this feedback
        if resumable and reason in {"host_contract_changed", "receiver_not_registered"}:
            result["receiver_check"]["check_args"].append("--queue")
        elif reason == "host_contract_changed" and alternate_route == "file_hook_queue":
            result["inspection_checklist"].append(
                "This chat's profile has the xdev file hook (documented-file-hook-v1); it delivers letters sent with --queue.")
        elif reason == "host_contract_changed":
            result["inspection_checklist"].append("This letter has no eligible alternate receiver in its original mode and profile.")
        elif reason == "profile_unverified":
            result["inspection_checklist"].append("If the original letter permits queue delivery, add --queue to its read-only ai --check.")
    if reason in {"receiver_not_registered", "unclassified_receiver", "recipe_policy_unverified"}:
        result.pop("drift_diff")
    return result


def signal(detail):
    """Sanitize at both ends. No free text, paths, opaque versions or receiver instructions travel."""
    if not isinstance(detail, dict):
        return None
    reason = detail.get("reason")
    if not isinstance(reason, str) or reason not in _REASONS:
        return None
    retry = detail.get("can_retry_after_check") is True
    public = {"reason": reason, "can_retry_after_check": retry and reason in _RESUMABLE}
    diff = detail.get("drift_diff")
    if reason not in {"unclassified_receiver", "receiver_not_registered", "recipe_policy_unverified"} and isinstance(diff, dict):
        cleaned = {key: diff[key] for key in ("expected", "observed")
                   if isinstance(diff.get(key), str) and diff[key] in _PUBLIC_LABELS}
        if cleaned:
            public["drift_diff"] = cleaned
    check = detail.get("receiver_check")
    facts = _public_facts(check.get("observations") if isinstance(check, dict) else detail.get("observations"))
    if facts:
        public["observations"] = facts
    if detail.get("alternate_route") == "file_hook_queue":
        public["alternate_route"] = "file_hook_queue"  # R06: a fixed code only
    return public


def native_check(client, native):
    """Project fixed failure outcomes from an already attempted adapter. Never query another host."""
    code = native.get("error_code")
    if not isinstance(code, str) or not isinstance(client, str):
        return None
    if (client == "claude" and code == "CLAUDE_OFFICIAL_CHANNEL_REQUIRED"
            and native.get("diagnostic_code") == "profile_seen_use_official_channel"
            and native.get("status") == "requires_receiver_binding" and native.get("submitted") is False):
        return {"reason": "placement_not_supported", "can_retry_after_check": False,
                "observations": {"host_process": "seen_by_receiver", "registration": "live_record"}}
    if (client, code) in {("codex", "CODEX_NATIVE_RECEIVER_REQUIRES_REGISTRATION"),
                          ("workbuddy", "WORKBUDDY_PLUGIN_NOT_ACTIVE"),
                          ("dsh", "DSH_RECEIVER_NOT_LOADED"), ("dsh", "DSH_SESSION_NOT_BOUND")}:
        if native.get("status") != "requires_activation":
            return None
        facts = {"registration": "no_current_registration_confirmed"}
        if code == "DSH_SESSION_NOT_BOUND":
            facts.update(registration="unlisted_in_live_receiver", host_process="seen_by_receiver",
                         protocol="xdev.dsh-bridge.v1")
        return {"reason": "receiver_not_registered", "can_retry_after_check": False, "observations": facts}
    if client == "workbuddy" and code == "WORKBUDDY_ADMISSION_TIMEOUT" and native.get("outcome") == "unknown":
        return {"reason": "exact_receipt_pending", "can_retry_after_check": False,
                "observations": {"registration": "recent_bridge_record", "protocol": "xdev.workbuddy-bridge.v1"}}
    if (client == "opencode" and native.get("outcome") == "unknown" and code in
            {"OPENCODE_TIMEOUT", "OPENCODE_START_UNVERIFIED", "OPENCODE_ADMISSION_UNVERIFIED", "OPENCODE_ACK_PERSIST_UNVERIFIED"}):
        active = native.get("observed_before_submit")
        facts = {}
        if active in ("active", "idle"):
            facts = {"host_process": "answered_activity_check", "protocol": "opencode.session.active"}
            if active == "active":
                facts["session_trace"] = "listed_active"
        if facts:
            return {"reason": "exact_receipt_pending", "can_retry_after_check": False, "observations": facts}
    return None


def sender_feedback(detail, client, session, identifier, *, alternate_route=None):
    """R06: the rebuilt feedback keeps the receiver's alternate route (or one the sender knows on this device), so it
    never says "no eligible alternate receiver" while the chat's file-hook route exists."""
    public = signal(detail)
    if not public:
        return None
    alternate = public.get("alternate_route") or (alternate_route if alternate_route == "file_hook_queue" else None)
    result = feedback(client, session, identifier, None, None, public["reason"],
                      can_retry=public["can_retry_after_check"], alternate_route=alternate)
    result.pop("drift_diff", None)
    if public.get("drift_diff"):
        result["drift_diff"] = public["drift_diff"]
    # The paired receiver supplies these observations. An older, reason-only
    # report cannot establish the local host's registration or version.
    result["receiver_check"]["observations"] = {**dict.fromkeys(_PUBLIC_FACTS, "unobserved"),
                                                **public.get("observations", {})}
    return result
