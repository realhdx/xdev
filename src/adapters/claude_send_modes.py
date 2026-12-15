"""P4 (1): what a Claude chat's delivery flags mean, and which route a send takes or would take.

- A default send (send_now) to the exact chat named in the envelope may use the hook reminder
  (claude_file_hook.file_hook_eligible); a mismatched session or claude_home is refused there.
- Claude has no xdev route that steers a running turn or waits for idle by itself. The hook reminder reaches the
  exact chat when it is idle or at its next turn, which is what --idle-only asks for; --steer falls back to it.
  Both are sent in the --queue form on the sending side, so the letter on the wire is one every receiver version
  already accepts (1.1.4 and 1.1.5 receivers reject steer/idle-only for Claude).
- route_taken names the route of an actual send result; plan names the route a send would take (msg preflight).
"""

ROUTES = ("legacy_pipe", "file_hook", "native_pipe", "official_channel", "inbox_only")
NOTE = {
    "idle_only": ("Claude: --idle-only was sent in the --queue form. The chat's xdev hook reminder reaches it when it "
                  "is idle or at its next turn."),
    "steer": ("Claude has no xdev route that steers a running turn. --steer fell back to the hook reminder (sent in "
              "the --queue form), which reaches the chat when it is idle or at its next turn."),
}
NOTE_ZH = {
    "idle_only": "Claude：--idle-only 已按 --queue 形式寄出，由该聊天的 xdev 钩子在它空闲或下一轮时提醒。",
    "steer": "Claude 没有能插入正在进行的一轮的 xdev 路线，--steer 已退回钩子提醒（按 --queue 形式寄出），在聊天空闲或下一轮时送到。",
}


def map_flags(client, steer, queue, idle_only):
    """(steer, queue, idle_only, mapping): Claude's --steer / --idle-only become the queue form; mapping says so."""
    if client != "claude" or queue or not (steer or idle_only):
        return steer, queue, idle_only, None
    requested = "steer" if steer else "idle_only"
    return False, True, False, {"client": "claude", "requested": requested, "sent_as": "queue",
                                "route": "hook_reminder", "fallback": requested == "steer",
                                "note": NOTE[requested], "note_zh": NOTE_ZH[requested]}


def _pipe_status(result):
    pipe = result.get("native_pipe") if isinstance(result.get("native_pipe"), dict) else {}
    return pipe.get("status"), pipe.get("mode")


def route_taken(result):
    """The route an actual Claude send result took, from its own fields: {"route", "beside"?, "reason"?}."""
    if not isinstance(result, dict):
        return None
    status, mode = _pipe_status(result)
    beside = []
    if result.get("backend") == "documented_file_changed_hook":
        route = "file_hook"
        if result.get("hook_status") == "reminded_by_pipe_route":
            route, beside = "native_pipe", ["file_hook_skipped_at_most_once"]
        elif status and status not in ("not_attempted", "deferred_to_hook", "reminded_by_hook_route"):
            beside = ["native_pipe"]
    elif result.get("native_pipe") and mode == "primary":
        route = "native_pipe"
    elif result.get("native_pipe") and status == "admitted":
        route = "native_pipe"
    elif result.get("admission_evidence") == "official_channel_receipt_tool" or result.get("backend") == "official_mcp_channel":
        route = "official_channel"
    elif result.get("evidence") == "original_trace_user_marker" or result.get("write_status"):
        route = "legacy_pipe"
    else:
        route = "inbox_only"
    out = {"route": route}
    if beside:
        out["beside"] = beside
    if route == "inbox_only" and result.get("diagnostic_code"):
        out["reason"] = str(result["diagnostic_code"])[:64]
    return out


def plan(routes):
    """msg preflight: the route each delivery choice would take, in the order the adapter tries them. Read-only."""
    try:
        views = {v.get("route"): v for v in routes or () if isinstance(v, dict)}
        legacy, hook, pipe = views.get("legacy_pipe", {}), views.get("file_hook", {}), views.get("native_pipe", {})
        hook_first = hook.get("usable_now") and hook.get("learned") == "verified"
        order = ((["file_hook"] if hook_first else []) + (["legacy_pipe"] if legacy.get("usable_now") else [])
                 + (["file_hook"] if hook.get("usable_now") and not hook_first else []))
        if order:
            expected = order[0]
        elif pipe.get("usable_now"):
            expected = "native_pipe"
        else:
            expected = "inbox_only"
        beside = ["native_pipe"] if expected == "file_hook" and pipe.get("usable_now") else []
        default = {"expected_route": expected, **({"beside": beside} if beside else {})}
        if expected == "inbox_only":
            default["note"] = ("No route can remind this chat now; the letter waits in its inbox and the chat's next "
                               "start reminds it when its profile has the xdev hook.")
        return {"send_now": default, "queue": dict(default),
                "idle_only": {"sent_as": "queue", "route": "hook_reminder", "note": NOTE["idle_only"]},
                "steer": {"sent_as": "queue", "route": "hook_reminder", "fallback": True, "note": NOTE["steer"]}}
    except Exception:
        return None
