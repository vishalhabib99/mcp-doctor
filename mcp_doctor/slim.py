"""`mcp-doctor slim`: stop a big MCP server from filling the agent's context.

An agent usually reads every tool definition before the user types anything, and a big
server's can be larger than the model's whole context window. Two uses:

    mcp-doctor slim                      what each installed server costs, and what it would cost
    mcp-doctor slim -- <server command>  run a stdio server behind three small tools

Behind slim the agent sees find_tools, read_tool and call_tool. It searches for what it
needs, gets that tool's full schema, and calls it. Everything else (resources, prompts,
progress, the results themselves) passes through unchanged.

read_tool runs only tools the server itself marks read-only, so allowing it in a client
doesn't also allow writes. A server that is already small is passed through as it is.
"""
from __future__ import annotations

import argparse
import difflib
import json
import math
import queue
import re
import shutil
import subprocess
import sys
import threading
import uuid
from collections import Counter
from typing import Any

from .guard import envelope_of

MIN_TOKENS = 5_000  # below this, the extra search step costs more than it saves
NAMES_CHARS = 5_000  # room for tool names in find_tools' description
SCHEMA_CHARS = 16_000  # room for full schemas in one search result
MAX_HITS = 10
MAX_PAGES = 200  # a server that never ends its list still gets an answer
_WORD = re.compile(r"[a-z]+|\d+")
_STOP = set("a an and are as at be by for from get in into is it its my of on or that the this to use with you your i me "
            "please can how do tool tools".split())


def size(tools: list[dict]) -> int:
    """About how many tokens an agent reads for these tools, at four characters a token."""
    return sum(len(json.dumps({k: t.get(k) for k in ("name", "description", "inputSchema")}, ensure_ascii=False)) for t in tools) // 4


def _words(text: str) -> list[str]:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text).lower()
    words = [w for w in _WORD.findall(text) if w not in _STOP]
    # Enough stemming for tool names: emails/email, creating/create, queries/query.
    out = []
    for w in words:
        for end, new in (("ies", "y"), ("ing", ""), ("ed", ""), ("es", ""), ("s", ""), ("e", "")):
            if w.endswith(end) and len(w) - len(end) >= 3:
                w = w[: -len(end)] + new
                break
        out.append(w)
    return out


class Index:
    """BM25 over each tool's name, description and argument names; the name counts most."""

    def __init__(self, tools: list[dict]):
        self.tools = {t["name"]: t for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)}
        self.docs: dict[str, Counter] = {}
        for name, t in self.tools.items():
            schema = t.get("inputSchema")
            props = schema.get("properties") if isinstance(schema, dict) else None
            words = Counter(_words(str(t.get("description") or "")))
            for w in _words(name) + _words(str(t.get("title") or "")):
                words[w] += 5
            for w in _words(" ".join(props) if isinstance(props, dict) else ""):
                words[w] += 1
            self.docs[name] = words
        self.lengths = {n: sum(d.values()) for n, d in self.docs.items()}
        self.average = (sum(self.lengths.values()) / len(self.lengths)) if self.lengths else 1
        self.df = Counter(w for d in self.docs.values() for w in d)

    def search(self, query: str, limit: int = MAX_HITS) -> list[str]:
        exact = [n for n in re.split(r"[\s,]+", query.strip()) if n in self.tools]
        scores: dict[str, float] = {}
        for w in set(_words(query)):
            if w not in self.df:
                continue
            idf = math.log(1 + (len(self.docs) - self.df[w] + 0.5) / (self.df[w] + 0.5))
            for n, d in self.docs.items():
                if d[w]:
                    scores[n] = scores.get(n, 0) + idf * d[w] * 2.2 / (d[w] + 1.2 * (0.25 + 0.75 * self.lengths[n] / self.average))
        ranked = sorted(scores, key=lambda n: (-scores[n], n))
        return list(dict.fromkeys(exact + ranked))[:limit]


def _read_only(tool: dict) -> bool:
    notes = tool.get("annotations")
    return isinstance(notes, dict) and notes.get("readOnlyHint") is True


def _first_sentence(text: Any) -> str:
    text = " ".join(str(text or "").split())
    return re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0][:200]


def facade(tools: list[dict], server: str = "") -> list[dict]:
    """The three tools an agent sees instead."""
    names, used = [], 0
    for t in tools:
        used += len(str(t.get("name"))) + 2
        if used > NAMES_CHARS:
            break
        names.append(str(t.get("name")))
    listed = ", ".join(names) + (f", and {len(tools) - len(names)} more" if len(names) < len(tools) else "")
    of = f" of {server}" if server else ""
    call = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Exact tool name from find_tools."},
            "arguments": {"type": "object", "description": "Arguments matching that tool's inputSchema.", "additionalProperties": True},
        },
        "required": ["name"],
    }
    out = [{
        "name": "find_tools",
        "description": f"Find the right tool{of} and get its input schema. Call this first, then run the tool with read_tool "
                       f"or call_tool. Search by what you want to do, or pass exact tool names for their schemas. "
                       f"The {len(tools)} tools: {listed}",
        "inputSchema": {"type": "object", "properties": {"query": {
            "type": "string", "description": "What you want to do, or tool names separated by commas."}}, "required": ["query"]},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    }]
    if any(_read_only(t) for t in tools):
        out.append({"name": "read_tool", "description": f"Run a read-only tool{of} found with find_tools.",
                    "inputSchema": call, "annotations": {"readOnlyHint": True}})
    out.append({"name": "call_tool", "description": f"Run any tool{of} found with find_tools, including ones that change or delete things.",
                "inputSchema": call, "annotations": {"readOnlyHint": False, "destructiveHint": True}})
    return out


def answer_search(index: Index, query: str) -> str:
    hits = index.search(query)
    if not hits:
        return "No tool matches. Try other words, or pass exact names from the list in find_tools' description."
    full, brief, used = [], [], 0
    for n in hits:
        t = index.tools[n]
        entry = {"name": n, "run_with": "read_tool" if _read_only(t) else "call_tool",
                 "description": t.get("description"), "inputSchema": t.get("inputSchema")}
        length = len(json.dumps(entry, ensure_ascii=False))
        if not full or (len(full) < 4 and used + length <= SCHEMA_CHARS):
            full.append(entry)
            used += length
        else:
            brief.append(f"- {n}: {_first_sentence(t.get('description'))}")
    text = json.dumps(full, ensure_ascii=False, separators=(",", ":"))
    if brief:
        text += "\n\nAlso matching (pass a name to find_tools for its schema):\n" + "\n".join(brief)
    return text


class Slim:
    def __init__(self, argv: list[str], min_tokens: int = MIN_TOKENS, client_in=None, client_out=None, err=None):
        self.argv, self.min_tokens = argv, min_tokens
        self.client_in = client_in or sys.stdin.buffer
        self.client_out = client_out or sys.stdout.buffer
        self.err = err or sys.stderr
        self.lock, self.out_lock, self.in_lock, self.fetch_lock = (threading.Lock() for _ in range(4))
        self.own: dict[str, queue.Queue] = {}
        self.own_id = f"mcp-doctor-slim-{uuid.uuid4().hex}-"  # random, so it can't match an id the client uses
        self.count = 0
        self.index: Index | None = None  # None again after the server says its list changed
        self.latest = Index([])
        self.extras: dict = {}  # what else the server's list result carried: resultType, ttlMs, cacheScope
        self.generation = 0
        self.small = False
        self.server_name = ""
        self.envelope: dict | None = None
        self.proc: subprocess.Popen | None = None

    # --- plumbing
    def to_client(self, msg: dict | bytes) -> None:
        data = msg if isinstance(msg, bytes) else json.dumps(msg, ensure_ascii=False).encode() + b"\n"
        with self.out_lock:
            self.client_out.write(data)
            self.client_out.flush()

    def to_server(self, msg: dict | bytes) -> None:
        data = msg if isinstance(msg, bytes) else json.dumps(msg, ensure_ascii=False).encode() + b"\n"
        with self.in_lock:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()

    def ask(self, method: str, params: dict, timeout: float = 60.0) -> dict:
        with self.lock:
            self.count += 1
            rid = f"{self.own_id}{self.count}"
            box = self.own[rid] = queue.Queue(1)
        if self.envelope:
            params = {**params, "_meta": dict(self.envelope)}
        try:
            self.to_server({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            return box.get(timeout=timeout)
        except queue.Empty:
            return {"error": {"code": -32000, "message": f"the server didn't answer {method} in time"}}
        finally:
            with self.lock:
                self.own.pop(rid, None)

    def load(self) -> dict | None:
        """Read the server's whole tool list once. Returns its error, if it gave one."""
        with self.fetch_lock:
            if self.index is not None:
                return None
            with self.lock:
                generation = self.generation
            tools: list[dict] = []
            extras: dict | None = None
            cursor, seen = None, set()
            for _ in range(MAX_PAGES):
                reply = self.ask("tools/list", {"cursor": cursor} if cursor else {})
                result = reply.get("result")
                if not isinstance(result, dict):
                    return reply.get("error") or {"code": -32000, "message": "the server sent no tool list"}
                tools += [t for t in result.get("tools") or [] if isinstance(t, dict)]
                if extras is None:
                    extras = {k: v for k, v in result.items() if k not in ("tools", "nextCursor")}
                cursor = result.get("nextCursor")
                if not cursor or cursor in seen:
                    break
                seen.add(cursor)
            index = Index(tools)
            with self.lock:
                if generation == self.generation:  # the list didn't change while it was read
                    self.index = index
                self.latest, self.extras = index, extras or {}
                self.small = size(tools) < self.min_tokens
            return None

    # --- what slim answers itself
    def reply(self, rid, result: dict) -> None:
        self.to_client({"jsonrpc": "2.0", "id": rid, "result": result})

    def say(self, msg: dict, text: str, error: bool = False) -> None:
        # The 2026-07-28 protocol requires resultType; older clients never see it.
        kind = {"resultType": "complete"} if envelope_of(msg) is not None else {}
        self.reply(msg["id"], {**kind, "content": [{"type": "text", "text": text}], "isError": error})

    def on_list(self, msg: dict) -> None:
        with self.lock:  # a client that asks again wants a fresh list
            self.index = None
        error = self.load()
        if error:
            self.to_client({"jsonrpc": "2.0", "id": msg["id"], "error": error})
            return
        tools = list(self.latest.tools.values())
        shown = tools if self.small else facade(tools, self.server_name)
        if not self.small:
            print(f"[mcp-doctor slim] {len(tools)} tools, ~{size(tools):,} tokens -> {len(shown)} tools, ~{size(shown):,} tokens",
                  file=self.err, flush=True)
        self.reply(msg["id"], {**self.extras, "tools": shown})

    def on_call(self, msg: dict, line: bytes) -> None:
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        name = params.get("name")
        given = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        error = self.load()
        if error:
            self.say(msg, f"The server's tools can't be listed: {error.get('message')}", True)
            return
        index = self.latest
        # A server that shrank keeps answering the three names until the app reads the list again,
        # unless one of them is a tool of its own.
        if name not in ("find_tools", "read_tool", "call_tool") or (self.small and name in index.tools):
            self.to_server(line)
            return
        if name == "find_tools":
            self.say(msg, answer_search(index, str(given.get("query") or "")))
            return
        target, arguments = given.get("name"), given.get("arguments")
        if isinstance(arguments, str):  # some models send the object as JSON text
            try:
                arguments = json.loads(arguments)
            except ValueError:
                pass
        arguments = {} if arguments is None else arguments
        tool = index.tools.get(target) if isinstance(target, str) else None
        if tool is None:
            near = difflib.get_close_matches(str(target), index.tools, 3, 0.5)
            self.say(msg, f"There is no tool named {target!r}." + (f" Close: {', '.join(near)}." if near else "")
                     + " Use find_tools to search.", True)
            return
        if name == "read_tool" and not _read_only(tool):
            self.say(msg, f"{target} isn't marked read-only by the server, so it wasn't run. Use call_tool.", True)
            return
        schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {}
        required = schema.get("required") if isinstance(schema.get("required"), list) else []
        missing = [r for r in required if not isinstance(arguments, dict) or r not in arguments]
        if missing or not isinstance(arguments, dict):
            what = f"is missing {', '.join(map(str, missing))}" if missing else "needs `arguments` to be an object"
            self.say(msg, f"{target} {what}, so it wasn't run. Its inputSchema: {json.dumps(schema, ensure_ascii=False)}", True)
            return
        # Same id and _meta, so the result, progress and cancellation all still line up.
        self.to_server({**msg, "params": {**params, "name": target, "arguments": arguments}})

    # --- the two directions
    def pump_client(self) -> None:
        for line in iter(self.client_in.readline, b""):
            try:
                msg = json.loads(line)
            except ValueError:
                msg = None
            envelope = envelope_of(msg)
            if envelope is not None:
                self.envelope = envelope
            mine = isinstance(msg, dict) and "id" in msg and msg.get("method") in ("tools/list", "tools/call")
            try:
                if mine:
                    args = (msg,) if msg["method"] == "tools/list" else (msg, line)
                    handler = self.on_list if msg["method"] == "tools/list" else self.on_call
                    threading.Thread(target=self._safely, args=(handler, msg["id"], args), daemon=True).start()
                else:
                    self.to_server(line)
            except (BrokenPipeError, OSError, ValueError):
                break
        with self.in_lock:
            try:
                self.proc.stdin.close()
            except OSError:
                pass

    def _safely(self, handler, rid, args) -> None:
        try:
            handler(*args)
        except Exception as e:  # the agent must get an answer whatever goes wrong
            print(f"[mcp-doctor slim] internal error: {e!r}", file=self.err, flush=True)
            try:
                self.to_client({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": f"mcp-doctor slim: {e}"}})
            except (OSError, ValueError):
                pass

    def pump_server(self) -> None:
        for line in iter(self.proc.stdout.readline, b""):
            try:
                msg = json.loads(line)
            except ValueError:
                msg = None
            if isinstance(msg, dict):
                rid = msg.get("id")
                if isinstance(rid, str) and rid.startswith(self.own_id):
                    with self.lock:
                        box = self.own.get(rid)
                    if box:
                        box.put(msg)
                    continue
                if msg.get("method") == "notifications/tools/list_changed":
                    with self.lock:
                        self.index = None
                        self.generation += 1
                result = msg.get("result")
                if isinstance(result, dict) and isinstance(result.get("serverInfo"), dict):
                    self.server_name = str(result["serverInfo"].get("title") or result["serverInfo"].get("name") or "")[:60]
            self.to_client(line)

    def run(self) -> int:
        program = shutil.which(self.argv[0]) or self.argv[0]
        try:
            self.proc = subprocess.Popen([program, *self.argv[1:]], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        except OSError as e:
            print(f"mcp-doctor slim: can't start {self.argv[0]}: {e}", file=self.err)
            return 127
        out = threading.Thread(target=self.pump_server, daemon=True)
        out.start()
        client = threading.Thread(target=self.pump_client, daemon=True)
        client.start()
        while self.proc.poll() is None:
            client.join(0.2)
            if not client.is_alive():  # the client is gone; give the server a moment to finish
                try:
                    self.proc.wait(5)
                except subprocess.TimeoutExpired:
                    self.proc.terminate()
                    try:
                        self.proc.wait(3)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait()
        out.join(timeout=5)
        return self.proc.returncode


# --- the report -------------------------------------------------------------------


def report(argv: list[str]) -> int:
    from . import checkup
    from .cli import _version

    parser = argparse.ArgumentParser(
        prog="mcp-doctor slim",
        usage="mcp-doctor slim [NAME ...] [--config FILE] [--json]\n       mcp-doctor slim [--min-tokens N] -- <server command> [args...]",
        description="Show how many tokens each installed MCP server's tool definitions cost and what they would cost behind slim, "
        "or, with a command after --, run that server behind slim. The report starts your servers and lists their tools; it never calls one.")
    parser.add_argument("names", nargs="*", metavar="NAME", help="only these servers (default: all)")
    parser.add_argument("--config", action="append", default=[], metavar="FILE", help="read this config instead of the installed apps (repeatable)")
    parser.add_argument("--timeout", type=float, default=checkup.DEFAULT_TIMEOUT, help="seconds to wait for each server")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)
    try:
        servers = checkup.installed(args.config)
    except OSError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.names:
        unknown = sorted(set(args.names) - {s.name for s in servers})
        if unknown:
            print(f"error: no installed server named {', '.join(unknown)}", file=sys.stderr)
            return 2
        servers = [s for s in servers if s.name in args.names]
    print(f"Measuring {len(servers)} server{'' if len(servers) == 1 else 's'}. No tools are called.", file=sys.stderr)
    with checkup.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda s: checkup._check(s, args.timeout), servers))
    rows, unmeasured = [], []
    for r in results:
        name = checkup.clean(r.server.name, r.server)
        if r.tools is None:
            unmeasured.append(name)
            continue
        now = size(r.listed)
        can = now >= MIN_TOKENS and not r.server.url
        rows.append({"name": name, "tools": r.tools, "tokens": now, "slim_tokens": size(facade(r.listed, name)) if can else None,
                     "remote": bool(r.server.url)})
    rows.sort(key=lambda r: -r["tokens"])
    if args.json:
        print(json.dumps({"servers": rows, "not_measured": unmeasured}, indent=2))
        return 0
    if not rows:
        print("No server could be measured. `mcp-doctor checkup` says why.")
        return 0
    wide = max(len(r["name"]) for r in rows)
    print(f"{'':{wide}}  tools   tokens now   behind slim")
    for r in rows:
        after = f"{r['slim_tokens']:>11,}" if r["slim_tokens"] else ("     remote" if r["remote"] and r["tokens"] >= MIN_TOKENS else "small enough")
        print(f"{r['name']:{wide}}  {r['tools']:>5}  {r['tokens']:>11,}   {after}")
    now = sum(r["tokens"] for r in rows)
    after = sum(r["slim_tokens"] or r["tokens"] for r in rows)
    print(f"\nTotal: about {now:,} tokens" + (f" -> {after:,}" if after < now else "") + ". Estimated at four characters a token.")
    if unmeasured:
        print(f"Not measured: {', '.join(unmeasured)}. `mcp-doctor checkup` says why.")
    if after < now:
        print(f"""
To put a server behind slim, change its entry in your app's config:
  "command": "uvx",
  "args": ["mcp-server-lint@{_version()}", "slim", "--", <the old command>, <the old args>]
Leave `env` as it is. First check the server's README: some have their own setting for fewer tools.
Only worth it in an app that loads every tool up front. Claude Code and others that load
tools on demand don't need it.""")
    return 0


def main(argv: list[str]) -> int:
    if "--" not in argv:
        return report(argv)
    i = argv.index("--")
    parser = argparse.ArgumentParser(prog="mcp-doctor slim", usage="mcp-doctor slim [--min-tokens N] -- <server command> [args...]")
    parser.add_argument("--min-tokens", type=int, default=MIN_TOKENS, metavar="N",
                        help=f"pass servers smaller than this through unchanged (default {MIN_TOKENS:,})")
    args = parser.parse_args(argv[:i])
    if not argv[i + 1:]:
        parser.error("give the server command after --")
    return Slim(argv[i + 1:], args.min_tokens).run()
