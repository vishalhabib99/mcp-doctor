"""A tiny stdio MCP server with one selectable fault. Standard library only."""
import json
import os
import subprocess
import sys
import time

mode = sys.argv[1] if len(sys.argv) > 1 else "ok"
if mode == "crash":
    print(f"Error: bad key {os.environ.get('API_KEY')}", file=sys.stderr)
    sys.exit(1)
if mode == "mcp2":
    sys.exit("ModuleNotFoundError: No module named 'mcp.server.fastmcp'")
if mode == "nokey":
    sys.exit("Error: BRAVE_API_KEY environment variable is required")
if mode == "port":
    sys.exit("Error: listen EADDRINUSE: address already in use :::3000")
if mode == "hang":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    with open(sys.argv[2], "w") as f:
        f.write(f"{os.getpid()} {child.pid}")
    time.sleep(120)
if mode == "child":  # exits by itself once stdin closes, but leaves a child behind
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with open(sys.argv[2], "w") as f:
        f.write(f"{os.getpid()} {child.pid}")
if mode == "noise":
    print("Server starting...", flush=True)


def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def tool(name, prop):
    return {"name": name, "description": "d", "inputSchema": {"type": "object", "properties": {"x": prop}}}


for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    if mode in ("modern", "refuses"):
        meta = (message.get("params") or {}).get("_meta") or {}
        if mode == "refuses" or meta.get("io.modelcontextprotocol/protocolVersion") != "2026-07-28" or \
                "io.modelcontextprotocol/clientCapabilities" not in meta:
            send({"id": message["id"], "error": {"code": -32602, "message": f"no {method} here"}})
            continue
    if method == "server/discover":
        send({"id": message["id"], "result": {"resultType": "complete", "supportedVersions": ["2026-07-28"], "capabilities": {"tools": {}}}})
    elif method == "initialize":
        if mode == "asks":
            send({"id": 99, "method": "ping"})
            assert json.loads(sys.stdin.readline()) == {"jsonrpc": "2.0", "id": 99, "result": {}}
        send({"id": message["id"], "result": {
            "protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "t", "version": sys.argv[2] if mode == "ok" and len(sys.argv) > 2 else "1"}}})
    elif method == "tools/list":
        if os.environ.get("T_TOOLS"):
            names = os.environ["T_TOOLS"].split(",")
            send({"id": message["id"], "result": {"tools": [tool(n, {"type": "string"}) for n in names]}})
        elif mode == "null":
            send({"id": message["id"], "result": {"tools": [tool("run", {"type": "string", "default": None})]}})
        elif not message["params"].get("cursor"):
            send({"id": message["id"], "result": {"tools": [tool("a", {"type": "string"})], "nextCursor": "2"}})
        else:
            send({"id": message["id"], "result": {"tools": [tool("b", {"type": ["string", "null"], "default": None})]}})
    elif method == "tools/call":
        sys.exit("checkup must never call a tool")
