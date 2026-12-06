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
    "recipe_policy_unverified": "Restore read access to the receiving device's local recipe history, then check the original letter ID.",
    "unclassified_receiver": "Compare the observed stage with the host's documented receiver settings and its last successful check.",
}
_RESUMABLE = {"receiver_not_registered", "host_contract_changed", "profile_unverified", "recipe_policy_unverified"}
_PUBLIC_LABELS = {"active-sidecar", "exact-grant", "known-outcome", "legacy-trace-v1", "missing-binding",
                  "official-channel-v1", "receipt-pending", "trace-immediate-v1", "trace-deferred-v1",
                  "unknown", "unverified", "unverified-live-version"}
_OBSERVATIONS = {
    "receiver_not_registered": ("registration", "unavailable"),
    "host_contract_changed": ("compatibility", "mismatch"),
    "placement_not_supported": ("delivery_mode", "unsupported"),
    "exact_receipt_pending": ("admission", "unconfirmed"),
    "profile_unverified": ("profile", "unconfirmed"),
    "recipe_policy_unverified": ("local_policy", "unconfirmed"),
    "unclassified_receiver": ("receiver", "unknown"),
}
_READINESS_REASONS = {
    "no_live_registration": "receiver_not_registered", "requires_activation": "receiver_not_registered",
    "no_host_receiver": "receiver_not_registered", "live_registration_unverified_version": "host_contract_changed",
    "requires_receiver_binding": "receiver_not_registered", "session_offline": "receiver_not_registered",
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
    else:
        code = reason if reason in _OBSERVATIONS else _READINESS_REASONS.get(reason) or _READINESS_REASONS.get(status)
        stage, observation = _OBSERVATIONS.get(code, ("receiver", "unknown"))
    check = {"side": side, "stage": stage, "observation": observation,
             "check_args": ["ai", "--check", "--client", client, "--session", session]}
    # These are observations, not a guessed application inventory. Only facts from
    # the selected receiver can fill an unknown. Private file names never leave it.
    facts = {"host_process": "unobserved", "host_version": "unobserved",
             "registration": "unobserved", "protocol": "unobserved", "session_trace": "unobserved"}
    if root is not None and client == "antigravity":
        binding = Path(root) / "state" / "antigravity-native" / "binding.json"
        try:
            facts["registration"] = "file_present" if binding.is_file() else "file_absent"
        except OSError:
            pass
    if reason in {"live_registration_unverified_version", "host_contract_changed"} and client == "claude":
        facts["host_process"] = "seen_by_receiver"
        facts["registration"] = "live_record"
    if client == "antigravity" and (registered or reason == "exact_receipt_pending"):
        facts.update(host_process="answered_inspection" if registered else "answered_submission",
                     protocol="xdev.antigravity.native-sidecar.v1")
        if reason == "exact_receipt_pending":
            facts["session_trace"] = "matching_notice_unconfirmed"
    version = detail.get("host_version")
    if isinstance(version, str) and re.fullmatch(r"\d{1,4}(?:\.\d{1,5}){1,3}", version):
        facts["host_version"] = version
    check["observations"] = facts
    if reason == "recipe_policy_unverified":
        check["inspect"] = [_REASONS[reason]]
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


def feedback(client, session, identifier, expected, observed, reason, *, can_retry=False, root=None):
    """The caller supplies static recipe labels. Arguments are never a shell string."""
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
    if client == "claude":
        if resumable and reason in {"host_contract_changed", "receiver_not_registered"}:
            result["receiver_check"]["check_args"].append("--queue")
        elif reason == "host_contract_changed":
            result["inspection_checklist"].append("This letter has no eligible alternate receiver in its original mode and profile.")
        elif reason == "profile_unverified":
            result["inspection_checklist"].append("If the original letter permits queue delivery, add --queue to its read-only ai --check.")
    if reason in {"receiver_not_registered", "unclassified_receiver", "recipe_policy_unverified"}:
        result.pop("drift_diff")
    return result


def signal(detail):
    """Keep only a fixed reason and a boolean in sender journals and mail-only RPC."""
    if not isinstance(detail, dict):
        return None
    reason = detail.get("reason")
    if not isinstance(reason, str) or reason not in _REASONS:
        return None
    retry = detail.get("can_retry_after_check") is True
    return {"reason": reason, "can_retry_after_check": retry and reason in _RESUMABLE}


def sender_feedback(detail, client, session, identifier):
    public = signal(detail)
    if not public:
        return None
    result = feedback(client, session, identifier, None, None, public["reason"],
                      can_retry=public["can_retry_after_check"])
    # Local profile or version observations need not leave the receiving device.
    result.pop("drift_diff", None)
    return result
