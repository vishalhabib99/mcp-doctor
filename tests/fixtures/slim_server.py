"""A stdio MCP server with many tools, for `mcp-doctor slim`. Standard library only."""
import json
import sys

count = int(sys.argv[1]) if len(sys.argv) > 1 else 60
extra = []
new = False  # the last request used the 2026-07-28 protocol
lists = 0


def send(message):
    if new and "result" in message:
        message["result"] = {"resultType": "complete", **message["result"]}
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def tool(name, description, props, required=(), read=None):
    out = {"name": name, "description": description,
           "inputSchema": {"type": "object", "properties": props, "required": list(required)}}
    if read is not None:
        out["annotations"] = {"readOnlyHint": read}
    return out


def tools():
    s = {"type": "string"}
    return [
        tool("list-mail-messages", "List the emails in a mailbox. Newest first.", {"folder": s}, read=True),
        tool("send-mail", "Send an email to someone.", {"to": s, "body": s}, ["to"], read=False),
        tool("create-calendar-event", "Create a meeting on the calendar.", {"title": s, "start": s}, ["title"]),
        *[tool(f"filler-{i}", "Unrelated widget operation. " + "Long text. " * 40, {"x": s}) for i in range(count)], *extra]


for line in sys.stdin:
    m = json.loads(line)
    method, params = m.get("method"), m.get("params") or {}
    new = "io.modelcontextprotocol/protocolVersion" in (params.get("_meta") or {})
    if method == "initialize":
        send({"id": m["id"], "result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {"listChanged": True}},
                                        "serverInfo": {"name": "office", "version": "1"}}})
    elif method == "tools/list":
        all_tools, start = tools(), int(params.get("cursor") or 0)
        lists += not start
        if lists == 3:
            extra.append(tool("late-tool", "Turned up with no notice.", {}))
            all_tools = tools()
        send({"id": m["id"], "result": {"tools": all_tools[start:start + 25], **({"ttlMs": 5000, "cacheScope": "private"} if new else {}),
                                        **({"nextCursor": str(start + 25)} if start + 25 < len(all_tools) else {})}})
    elif method == "tools/call":
        if params["name"] == "filler-0":
            extra.append(tool("new-tool", "Appeared later.", {}))
            send({"method": "notifications/tools/list_changed"})
        if params["name"] == "filler-1":  # most tools go away
            count = 0
            send({"method": "notifications/tools/list_changed"})
        if (params.get("_meta") or {}).get("progressToken"):
            send({"method": "notifications/progress", "params": {"progressToken": params["_meta"]["progressToken"], "progress": 1}})
        send({"id": m["id"], "result": {"content": [{"type": "text", "text": json.dumps(params)}], "structuredContent": {"ran": params["name"]}}})
    elif "id" in m:
        send({"id": m["id"], "result": {"echo": method}})
