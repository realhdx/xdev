"""Standard MCP stdio fixture whose public contract can change between connections."""

import json
import sys
from pathlib import Path

base = Path(sys.argv[1])
settings = json.loads((base / "revision.json").read_text())
revision = settings["revision"]
client = "future-studio"
placements = settings.get("placements", ["current_turn"])
roles = {
    "resolve": ({"session": "room"}, {"session": "room", "instance": "owner", "original": "owned"}),
    "submit": ({"session": "room", "notice_id": "envelope", "text": "body", "message_id": "letter"},
               {"session": "room", "notice_id": "envelope", "accepted": "ok", "placement": "placement"}),
}


def definition(role):
    inputs, outputs = ({key: word + revision for key, word in fields.items()} for fields in roles[role])
    schema = {"type": "object"}
    if role == "submit" and settings.get("bad_output"):
        schema["properties"] = {outputs["accepted"]: {"type": "string"}}
    if role == "submit" and settings.get("incompatible_branches"):
        schema["oneOf"] = [
            {"properties": {outputs["placement"]: {"enum": ["next_turn"]}}},
            {"properties": {outputs["accepted"]: {"const": False}}},
        ]
    if role == "submit" and len(placements) > 1:
        inputs["mode"] = "mode" + revision
    meta = {"version": 1, "role": role, "client": client, "inputs": inputs, "outputs": outputs}
    if role == "submit":
        meta["placements"] = placements
    return {
        "name": role + revision,
        "inputSchema": {"type": "object", "properties": {key: {"type": "string"} for key in inputs.values()},
                        "required": list(inputs.values()), "additionalProperties": False},
        "outputSchema": schema,
        "annotations": {"readOnlyHint": role == "resolve"},
        "_meta": {"io.xdev/receiver": meta},
    }


def call(name, args):
    role = "submit" if name == "submit" + revision else "resolve"
    with (base / "trace.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps([role, name, args]) + "\n")
    room = args["room" + revision]
    if role == "resolve":
        out = {"room": room, "owner": settings.get("instance", "first"), "owned": room == "chat-7"}
    else:
        selected = "current_turn" if args.get("mode" + revision) == "send_now" else placements[0]
        out = {"room": room, "ok": True, "envelope": args["envelope" + revision],
               "placement": settings.get("ack", selected)}
    return {"content": [], "structuredContent": {field + revision: value for field, value in out.items()}}


for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    params = request.get("params", {})
    if method == "initialize":
        result = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "Future Studio", "version": revision + ".0"}}
    elif method == "tools/list":
        result = {"tools": [definition("resolve"), definition("submit")]}
    elif method == "tools/call":
        result = call(params["name"], params["arguments"])
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
