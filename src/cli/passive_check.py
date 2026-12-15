"""Coalesce passive caller checks. Explicit ai --check and mail delivery use fresh observations."""

from collections import OrderedDict
from contextvars import copy_context
from threading import Event, Lock, Thread
from time import monotonic


_lock = Lock()
_checks = OrderedDict()
_shown = OrderedDict()
_pending = {}
_TTL = 5
_BUDGET = 0.25


def inspect(root, endpoint, probe):
    """Bound wait time and in-flight work, including when a native probe stalls."""
    if not endpoint:
        return probe(root, None)
    fallback = {"return_address_known": True, "bidirectional_ready": None, "return_session_status": "address_only"}
    key = (str(root), tuple(sorted(endpoint.items())))
    with _lock:
        cached = _checks.get(key)
        if cached and cached[1].get("return_session_status") != "address_only" and monotonic() - cached[0] < _TTL:
            return cached[1].copy()
        done = _pending.get(key)
        if done is None:
            if len(_pending) >= 4:
                return fallback
            done = _pending[key] = Event()

            def run():
                result = fallback
                try:
                    result = probe(root, endpoint)
                    check = result.get("receiver_check") or {}
                    if check.get("observation") not in {"unavailable", "mismatch", "unsupported", "route_retired"}:
                        result = {k: v for k, v in result.items() if k != "receiver_check"}
                except Exception:
                    pass  # An optional observation may be unavailable; never return its exception text.
                finally:
                    with _lock:
                        _checks[key] = (monotonic(), result)
                        _checks.move_to_end(key)
                        if len(_checks) > 128:
                            _checks.popitem(last=False)
                        _pending.pop(key, None)
                        done.set()

            context = copy_context()
            try:
                Thread(target=context.run, args=(run,), daemon=True, name="xdev-passive-check").start()
            except RuntimeError:
                _pending.pop(key, None)
                return fallback
    if done.wait(_BUDGET):
        with _lock:
            cached = _checks.get(key)
            if cached:
                return cached[1].copy()
    return fallback


def who_hint(root, endpoint, probe):
    """Offer one short actionable reminder for the same observed fault per interval."""
    check = inspect(root, endpoint, probe).get("receiver_check")
    key = (str(root), tuple(sorted(endpoint.items())))
    with _lock:
        if not check:
            return None
        fingerprint = (check["stage"], check["observation"])
        previous = _shown.get(key)
        now = monotonic()
        if previous and previous[0] == fingerprint and now - previous[1] < _TTL:
            return None
        _shown[key] = (fingerprint, now)
        _shown.move_to_end(key)
        if len(_shown) > 128:
            _shown.popitem(last=False)
    return {field: check[field] for field in ("side", "stage", "observation", "check_args")}
