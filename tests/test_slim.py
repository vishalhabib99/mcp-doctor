import json
import subprocess
import sys
from pathlib import Path

import pytest

from mcp_doctor import slim

SERVER = str(Path(__file__).parent / "fixtures" / "slim_server.py")


class Client:
    def __init__(self, *args, options=()):
        self.p = subprocess.Popen([sys.executable, "-m", "mcp_doctor.cli", "slim", *options, "--", sys.executable, SERVER, *args],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
        self.n, self.notes = 0, []
        self.ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})

    def ask(self, method, params=None):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}}) + "\n")
        self.p.stdin.flush()
        while True:
            m = json.loads(self.p.stdout.readline())
            if "method" in m:
                self.notes.append(m)
                continue
            assert m["id"] == self.n
            return m["result"]

    def call(self, name, arguments, **more):
        return self.ask("tools/call", {"name": name, "arguments": arguments, **more})

    def text(self, name, arguments):
        r = self.call(name, arguments)
        return r["content"][0]["text"], bool(r.get("isError"))


@pytest.fixture
def client():
    made = []

    def make(*args, **kw):
        made.append(Client(*args, **kw))
        return made[-1]
    yield make
    for c in made:
        c.p.stdin.close()
        assert c.p.wait(10) == 0  # the server and slim both stop when the client leaves


def test_a_big_server_becomes_three_tools(client):
    tools = client().ask("tools/list")["tools"]
    assert [t["name"] for t in tools] == ["find_tools", "read_tool", "call_tool"]
    assert "send-mail" in tools[0]["description"] and "63 tools" in tools[0]["description"]  # every page was read
    assert slim.size(tools) < 1000


def test_a_small_server_is_left_alone(client):
    c = client("0")
    assert [t["name"] for t in c.ask("tools/list")["tools"]] == ["list-mail-messages", "send-mail", "create-calendar-event"]
    assert c.call("send-mail", {"to": "a"})["structuredContent"] == {"ran": "send-mail"}


def test_find_then_call(client):
    c = client()
    text, _ = c.text("find_tools", {"query": "schedule a meeting"})
    assert text.startswith('[{"name":"create-calendar-event"') and '"required":["title"]' in text
    r = c.call("call_tool", {"name": "create-calendar-event", "arguments": {"title": "Sync"}}, _meta={"progressToken": 7})
    assert json.loads(r["content"][0]["text"]) == {"name": "create-calendar-event", "arguments": {"title": "Sync"}, "_meta": {"progressToken": 7}}
    assert r["structuredContent"] == {"ran": "create-calendar-event"}
    assert c.notes[-1]["params"]["progressToken"] == 7


def test_read_tool_never_runs_a_write(client):
    c = client()
    assert c.call("read_tool", {"name": "list-mail-messages"})["structuredContent"] == {"ran": "list-mail-messages"}
    for name in ("send-mail", "create-calendar-event"):  # marked as a write, and not marked at all
        text, error = c.text("read_tool", {"name": name, "arguments": {"to": "a", "title": "b"}})
        assert error and "wasn't run" in text


@pytest.mark.parametrize("arguments, says", [
    ({"name": "send-mial", "arguments": {}}, "Close: send-mail"),
    ({"name": "send-mail", "arguments": {}}, "is missing to"),
    ({"name": "send-mail", "arguments": "[1]"}, "missing to"),
    ({"arguments": {}}, "no tool named None"),
])
def test_a_bad_call_is_explained_and_not_sent(client, arguments, says):
    text, error = client().text("call_tool", arguments)
    assert error and says in text


def test_arguments_sent_as_json_text_still_work(client):
    r = client().call("call_tool", {"name": "send-mail", "arguments": '{"to": "a"}'})
    assert json.loads(r["content"][0]["text"])["arguments"] == {"to": "a"}


def test_a_changed_list_is_read_again(client):
    c = client()
    assert "No tool matches" in c.text("find_tools", {"query": "appeared"})[0]
    c.call("call_tool", {"name": "filler-0", "arguments": {}})
    assert c.notes[-1]["method"] == "notifications/tools/list_changed"
    assert '"new-tool"' in c.text("find_tools", {"query": "appeared"})[0]


def test_the_three_tools_still_work_after_the_server_shrinks(client):
    c = client()
    c.ask("tools/list")
    c.call("call_tool", {"name": "filler-1", "arguments": {}})
    # The app hasn't asked for the list again, so it still holds the three tools.
    assert c.call("call_tool", {"name": "send-mail", "arguments": {"to": "a"}})["structuredContent"] == {"ran": "send-mail"}
    assert "send-mail" in c.text("find_tools", {"query": "email"})[0]
    assert "send-mail" in [t["name"] for t in c.ask("tools/list")["tools"]]  # small now, so its own tools show
    assert c.call("send-mail", {"to": "a"})["structuredContent"] == {"ran": "send-mail"}


NEW = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
                 "io.modelcontextprotocol/clientCapabilities": {}}}


def test_the_newer_protocol_gets_its_required_fields(client):
    c = client()
    got = c.ask("tools/list", NEW)
    assert len(got.pop("tools")) == 3 and got == {"resultType": "complete", "ttlMs": 5000, "cacheScope": "private"}
    assert c.call("find_tools", {"query": "mail"}, **NEW)["resultType"] == "complete"
    assert c.call("call_tool", {"name": "send-mail", "arguments": {}}, **NEW)["resultType"] == "complete"
    assert "resultType" not in c.call("find_tools", {"query": "mail"})  # an older client


def test_asking_for_the_list_again_reads_it_again(client):
    c = client()
    for expected in ("The 63 tools", "The 63 tools", "The 64 tools"):  # the server adds one and says nothing
        assert expected in c.ask("tools/list")["tools"][0]["description"]


def test_everything_else_passes_through(client):
    assert client().ask("resources/list") == {"echo": "resources/list"}


def test_a_client_id_that_looks_like_ours_still_gets_its_reply(client):
    c = client()
    c.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": "mcp-doctor-slim-1", "method": "resources/list"}) + "\n")
    c.p.stdin.flush()
    assert json.loads(c.p.stdout.readline())["id"] == "mcp-doctor-slim-1"


def test_a_list_that_never_ends_still_gets_an_answer(monkeypatch):
    s, asked = slim.Slim([]), []

    def ask(method, params):
        asked.append(params)
        assert len(asked) <= slim.MAX_PAGES
        return {"result": {"tools": [{"name": f"t{len(asked)}"}], "nextCursor": str(len(asked))}}
    monkeypatch.setattr(s, "ask", ask)
    assert s.load() is None and len(s.latest.tools) == slim.MAX_PAGES


def test_a_huge_schema_does_not_crowd_out_the_answer():
    big = [{"name": f"mail-{i}", "description": "Mail. More.", "inputSchema": {"x": "y" * 15_000}} for i in range(8)]
    text = slim.answer_search(slim.Index(big), "mail")
    assert len(text) < 2 * slim.SCHEMA_CHARS and "- mail-7: Mail." in text


def test_the_report(tmp_path, capsys):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"mcpServers": {
        "big": {"command": sys.executable, "args": [SERVER], "env": {"K": "hunter2secret"}},
        "small": {"command": sys.executable, "args": [SERVER, "0"]}, "gone": {"command": "no-such-program-xyz"}}}))
    assert slim.main(["--config", str(path), "--json"]) == 0
    got = json.loads(capsys.readouterr().out)
    big, small = got["servers"]
    assert (big["name"], big["tools"]) == ("big", 63) and big["slim_tokens"] < 1000 < 5000 < big["tokens"]
    assert small["slim_tokens"] is None and got["not_measured"] == ["gone"]
    slim.main(["--config", str(path)])
    out = capsys.readouterr().out
    assert "behind slim" in out and '"slim", "--"' in out and "hunter2secret" not in out
