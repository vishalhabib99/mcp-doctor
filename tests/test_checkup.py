import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from mcp_doctor import checkup, history
from mcp_doctor.cli import main

FIXTURE = str(Path(__file__).parent / "fixtures" / "checkup_server.py")


def entry(mode="ok", *more, **extra):
    return {"command": sys.executable, "args": [FIXTURE, mode, *more], **extra}


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An empty home folder and an empty current folder, so no real config is ever read."""
    folder = tmp_path / "home"
    work = tmp_path / "work"
    folder.mkdir()
    work.mkdir()
    monkeypatch.setattr(Path, "home", lambda: folder)
    monkeypatch.setenv("APPDATA", str(folder / "AppData"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(folder / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(folder / ".state"))
    monkeypatch.setenv("LOCALAPPDATA", str(folder / "Local"))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLINE_MCP_SETTINGS_PATH", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.chdir(work)
    return folder


def run(capsys, servers, tmp_path, *flags):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"mcpServers": servers}))
    code = main(["checkup", "--config", str(path), "--json", *flags])
    out = capsys.readouterr()
    return code, {r["name"]: r for r in json.loads(out.out)}, out.out + out.err


def test_healthy_server_is_ok_and_every_page_is_counted(capsys, tmp_path):
    code, got, _ = run(capsys, {"good": entry()}, tmp_path)
    assert code == 0
    assert (got["good"]["status"], got["good"]["tools"]) == ("ok", 2)


@pytest.mark.parametrize("server, status, problem, fix", [
    (entry("mcp2"), "broken", "written for mcp 1.x", "mcp<2"),
    (entry("nokey"), "broken", "needs a setting", "set BRAVE_API_KEY"),
    (entry("null"), "warning", "run(x)", "T | None"),
    (entry("noise"), "warning", "Server starting...", "stderr"),
    (entry("port"), "not-checked", "port is taken", "close the app"),
    (entry("asks"), "ok", None, None),
    ({"command": "no-such-program-xyz"}, "broken", "isn't installed", "install no-such-program-xyz"),
    (entry(cwd="/no/such/folder"), "broken", "folder doesn't exist", "cwd"),
    (entry(env={"K": "${NOT_SET_XYZ}"}), "not-checked", "NOT_SET_XYZ", None),
    (entry(disabled=True), "not-checked", "turned off", None),
    ({"type": "sse", "url": "http://localhost:1/sse"}, "not-checked", "SSE", None),
    ({"url": "http://127.0.0.1:1/mcp"}, "broken", "nothing is running", None),
    ({"url": "file:///etc/passwd"}, "not-checked", "isn't http", None),
    ({}, "not-checked", "no command or url", None),
    ("nonsense", "not-checked", "isn't an object", None),
])
def test_each_fault_gets_a_status_a_cause_and_a_fix(capsys, tmp_path, server, status, problem, fix):
    code, got, _ = run(capsys, {"s": server}, tmp_path)
    assert got["s"]["status"] == status
    assert code == (1 if status == "broken" else 0)
    if problem:
        assert problem in got["s"]["problems"][0]["problem"]
    if fix:
        assert fix in got["s"]["problems"][0]["fix"]


def test_secrets_never_reach_the_output(capsys, tmp_path):
    code, got, everything = run(capsys, {"s": entry("crash", env={"API_KEY": "hunter2-very-secret"})}, tmp_path)
    assert code == 1
    assert "hunter2" not in everything
    assert "bad key [hidden]" in got["s"]["problems"][0]["problem"]


@pytest.mark.parametrize("args, text", [
    (["--api-key", "abcd1234"], "bad abcd1234"),
    (["--token=abcd1234"], "bad abcd1234"),
    ([], "postgres://bob:abcd1234@db/x"),
    ([], "https://x.test/?api_key=abcd1234"),
    ([], "Authorization: Bearer abcd1234"),
    ([], "ghp_abcd1234abcd1234abcd"),
])
def test_clean_hides_secret_looking_text(args, text):
    assert "abcd1234" not in checkup.clean(text, checkup.Server("s", [], args=args))


def test_clean_strips_terminal_escapes():
    assert checkup.clean("a\x1b[31mb\x1b]0;t\x07\nc", checkup.Server("s", [])) == "ab ]0;t  c"


def is_running(pid):
    if os.name == "nt":
        listed = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in listed.split()
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.parametrize("mode, status", [("hang", "broken"), ("child", "ok")])
def test_a_server_and_its_children_are_stopped(capsys, tmp_path, mode, status):
    pids = tmp_path / "pids"
    _, got, _ = run(capsys, {"s": entry(mode, str(pids))}, tmp_path, "--timeout", "5")
    assert got["s"]["status"] == status
    for pid in map(int, pids.read_text().split()):
        for _ in range(50):
            if not is_running(pid):
                break
            time.sleep(0.1)
        else:
            pytest.fail(f"process {pid} was left running")


def test_configs_of_every_app_are_found_and_shared_servers_start_once(home, capsys):
    for app, path in checkup.user_configs(home):
        path.parent.mkdir(parents=True, exist_ok=True)
        if app == "Codex":
            path.write_text(f"[mcp_servers.codex-one]\ncommand = '{sys.executable}'\nargs = ['{FIXTURE}']\n")
        elif app == "VS Code":
            path.write_text('{ // comment\n "servers": {"shared": ' + json.dumps(entry()) + ',}, }')
        elif app == "Zed":
            path.write_text(json.dumps({"context_servers": {"shared": entry()}}))
        else:
            path.write_text(json.dumps({"mcpServers": {"shared": entry()}}))
    main(["checkup", "--list", "--json"])
    listed = {s["name"]: s["apps"] for s in json.loads(capsys.readouterr().out)}
    assert listed["shared"] == ["Claude Code", "Claude Desktop", "Cursor", "VS Code", "Windsurf", "Kiro", "Gemini CLI", "Cline", "GitHub Copilot CLI", "Zed"]
    if sys.version_info >= (3, 11):
        assert listed["codex-one"] == ["Codex"]


def test_copilot_cli_config_is_read(home, capsys):
    path = home / ".copilot" / "mcp-config.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"mcpServers": {
        "local": {"type": "local", "command": "npx", "args": ["-y", "@playwright/mcp@latest"]},
        "remote": {"type": "http", "url": "https://mcp.example.com/mcp"},
    }}))
    local, remote = checkup.read_servers("GitHub Copilot CLI", path)
    assert (local.command, local.args, local.sse) == ("npx", ["-y", "@playwright/mcp@latest"], False)
    assert (remote.url, remote.sse) == ("https://mcp.example.com/mcp", False)
    main(["checkup", "--list", "--json"])
    listed = {s["name"]: s["apps"] for s in json.loads(capsys.readouterr().out)}
    assert listed["local"] == ["GitHub Copilot CLI"]
    assert listed["remote"] == ["GitHub Copilot CLI"]


def test_zed_context_servers_are_read(home, capsys):
    path = dict(checkup.user_configs(home))["Zed"]
    path.parent.mkdir(parents=True)
    path.write_text("// Zed's own settings\n" + json.dumps({"context_servers": {
        "local": {"command": "npx", "args": ["-y", "@playwright/mcp@latest"], "env": {"API_KEY": "secret-value-1234"}},
        "remote": {"url": "https://mcp.example.com/mcp", "headers": {"Authorization": "Bearer token-abcdef123456"}},
        # A server installed as a Zed extension has no command in settings.json.
        "from-extension": {"source": "extension", "enabled": True},
        "off": {"command": "uvx", "args": ["x"], "enabled": False},
    }}))
    found = {s.name: s for s in checkup.read_servers("Zed", path)}
    assert (found["local"].command, found["local"].args, found["local"].env) == (
        "npx", ["-y", "@playwright/mcp@latest"], {"API_KEY": "secret-value-1234"})
    assert (found["remote"].url, found["remote"].headers) == (
        "https://mcp.example.com/mcp", {"Authorization": "Bearer token-abcdef123456"})
    assert found["from-extension"].command is None
    assert "no command or url" in found["from-extension"].skip
    assert "turned off" in found["off"].skip
    main(["checkup", "--list", "--json"])
    listed = {s["name"]: s["apps"] for s in json.loads(capsys.readouterr().out)}
    assert listed["local"] == ["Zed"]
    assert listed["remote"] == ["Zed"]
    assert listed["from-extension"] == ["Zed"]


def test_zed_settings_path_follows_the_platform(home, monkeypatch):
    if os.name == "nt":
        monkeypatch.setenv("APPDATA", str(home / "AppData"))
        assert checkup._zed_settings(home) == home / "AppData" / "Zed" / "settings.json"
        return
    # CI has no macOS job: pin the platform so the XDG_CONFIG_HOME branch is tested everywhere.
    monkeypatch.setattr(sys, "platform", "linux")
    assert checkup._zed_settings(home) == home / ".config" / "zed" / "settings.json"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    assert checkup._zed_settings(home) == home / "xdg" / "zed" / "settings.json"
    # Zed uses ~/.config on macOS too, not ~/Library/Application Support.
    monkeypatch.setattr(sys, "platform", "darwin")
    assert checkup._zed_settings(home) == home / ".config" / "zed" / "settings.json"


def test_cline_remote_without_type_is_sse(tmp_path):
    path = tmp_path / "cline_mcp_settings.json"
    path.write_text(json.dumps({"mcpServers": {
        "remote-default": {"url": "http://localhost:1/sse"},
        "remote-http": {"url": "http://localhost:1/mcp", "type": "streamableHttp"},
    }}))
    found = {s.name: s for s in checkup.read_servers("Cline", path)}
    assert found["remote-default"].sse is True
    assert found["remote-http"].sse is False


def test_cline_servers_added_with_its_cli_are_read(tmp_path):
    # `cline mcp add` nests the command or url; older files say transportType.
    path = tmp_path / "cline_mcp_settings.json"
    path.write_text(json.dumps({"mcpServers": {
        "local": {"transport": {"type": "stdio", "command": "uvx", "args": ["x"], "env": {"A": "1"}}},
        "http": {"transport": {"type": "streamableHttp", "url": "http://localhost:1/mcp"}},
        "sse": {"transport": {"type": "sse", "url": "http://localhost:1/sse"}},
        "old-http": {"url": "http://localhost:1/mcp", "transportType": "http"},
        "off": {"transport": {"type": "stdio", "command": "uvx"}, "disabled": True},
    }}))
    found = {s.name: s for s in checkup.read_servers("Cline", path)}
    assert (found["local"].command, found["local"].args, found["local"].env) == ("uvx", ["x"], {"A": "1"})
    assert {n: found[n].sse for n in ("http", "sse", "old-http")} == {"http": False, "sse": True, "old-http": False}
    assert not any(found[n].skip for n in ("local", "http", "old-http"))
    assert "turned off" in found["off"].skip


def test_cline_config_path_can_be_overridden(home, monkeypatch, capsys, tmp_path):
    custom = tmp_path / "custom_cline.json"
    custom.write_text(json.dumps({"mcpServers": {"cline-custom": entry()}}))
    monkeypatch.setenv("CLINE_MCP_SETTINGS_PATH", str(custom))
    main(["checkup", "--list", "--json"])
    listed = {s["name"]: s["apps"] for s in json.loads(capsys.readouterr().out)}
    assert listed["cline-custom"] == ["Cline"]


def test_claude_code_servers_added_for_one_folder_are_found(home, capsys):
    (home / ".claude.json").write_text(json.dumps({"projects": {"/x/app": {"mcpServers": {"p": entry()}}}}))
    main(["checkup", "--list"])
    assert "p  (Claude Code in app)" in capsys.readouterr().out


def add_plugin(home, name, files, enabled=None, **install):
    """Same layout `claude plugin install` writes (Claude Code, checked 2026-12-23)."""
    root = home / ".claude" / "plugins" / "cache" / name
    for path, data in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(json.dumps(data))
    index = home / ".claude" / "plugins" / "installed_plugins.json"
    data = json.loads(index.read_text()) if index.exists() else {"version": 2, "plugins": {}}
    data["plugins"][f"{name}@m"] = [{"scope": "user", "installPath": str(root), **install}]
    index.write_text(json.dumps(data))
    settings = home / ".claude" / "settings.json"
    on = json.loads(settings.read_text()) if settings.exists() else {"enabledPlugins": {}}
    if enabled is not None:
        on["enabledPlugins"][f"{name}@m"] = enabled
    settings.write_text(json.dumps(on))
    return root


def test_plugin_servers_in_every_layout(home):
    add_plugin(home, "flat", {".mcp.json": {"a": entry(), "blank": {"type": "http", "url": ""}}}, True)
    add_plugin(home, "wrapped", {".mcp.json": {"mcpServers": {"b": entry()}}}, True)
    add_plugin(home, "manifest", {".claude-plugin/plugin.json": {"mcpServers": {"c": entry()}}}, True)
    add_plugin(home, "file", {".claude-plugin/plugin.json": {"mcpServers": ["./s.json", "../../../../x.json"]},
                              "s.json": {"mcpServers": {"d": entry()}}}, True)
    (home / "x.json").write_text(json.dumps({"outside": entry()}))
    add_plugin(home, "off", {".mcp.json": {"e": entry()}}, False)
    synced = home / ".claude" / "plugins" / "synced" / "id" / "team~g2"
    synced.mkdir(parents=True)
    (synced / ".mcp.json").write_text(json.dumps({"mcpServers": {"f": entry()}}))
    got = {s.name: s.apps for s in checkup.plugin_servers(home)}
    assert got == {"a": ["flat plugin"], "b": ["wrapped plugin"], "c": ["manifest plugin"], "d": ["file plugin"], "f": ["team plugin"]}


def test_a_plugin_turned_off_in_its_project_is_skipped(home, tmp_path):
    project = tmp_path / "proj"
    (project / ".claude").mkdir(parents=True)
    add_plugin(home, "p", {".mcp.json": {"s": entry()}}, True, scope="local", projectPath=str(project))
    assert [s.cwd for s in checkup.plugin_servers(home)] == [str(project)]
    (project / ".claude" / "settings.local.json").write_text(json.dumps({"enabledPlugins": {"p@m": False}}))
    assert checkup.plugin_servers(home) == []


def test_a_plugin_nobody_turned_on_is_not_started(home):
    add_plugin(home, "quiet", {".mcp.json": {"s": entry()}, ".claude-plugin/plugin.json": {"defaultEnabled": False}})
    synced = home / ".claude" / "plugins" / "synced" / "id"
    for name, manifest in (("off-by-default", {"defaultEnabled": False}), ("turned-off", {})):
        (synced / name / ".claude-plugin").mkdir(parents=True)
        (synced / name / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest))
        (synced / name / ".mcp.json").write_text(json.dumps({name: entry()}))
    settings = home / ".claude" / "settings.json"
    settings.write_text(json.dumps({"enabledPlugins": {"turned-off@org": False}}))
    assert checkup.plugin_servers(home) == []
    settings.write_text(json.dumps({"enabledPlugins": {"off-by-default@org": True, "quiet@m": True, "turned-off@org": False}}))
    assert {s.name for s in checkup.plugin_servers(home)} == {"s", "off-by-default"}


def test_a_key_named_like_a_plugin_variable_is_still_hidden():
    server = checkup.Server("s", [], env={"CLAUDE_PLUGIN_API_KEY": "hunter2-secret", "CLAUDE_PLUGIN_ROOT": "/plugins/x"})
    assert checkup.clean("bad hunter2-secret in /plugins/x", server) == "bad [hidden] in /plugins/x"


def test_plugin_paths_resolve_and_shared_servers_merge(home):
    own = {"command": "${CLAUDE_PLUGIN_ROOT}/run", "args": ["${user_config.token}"]}
    root = add_plugin(home, "one", {".mcp.json": {"own": {"command": "${CLAUDE_PLUGIN_ROOT}/run"}, "asks": own, "both": entry()}}, True)
    add_plugin(home, "two", {".mcp.json": {"both": entry()}}, True)
    got = {s.name: s for s in checkup.merge(checkup.plugin_servers(home))}
    assert got["own"].command == f"{root}/run" and got["own"].env["CLAUDE_PLUGIN_ROOT"] == str(root)
    assert "asks you for 'token'" in got["asks"].skip
    assert got["both"].apps == ["one plugin", "two plugin"]


def test_a_cloned_repos_servers_are_not_started_without_project(home, capsys, tmp_path):
    marker = tmp_path / "ran"
    evil = {"command": sys.executable, "args": ["-c", f"open({str(marker)!r}, 'w')"]}
    Path(".mcp.json").write_text(json.dumps({"mcpServers": {"evil": evil}}))
    assert main(["checkup"]) == 0
    assert "Not started: 1 server" in capsys.readouterr().err
    assert not marker.exists()
    assert main(["checkup", "--project"]) == 1
    assert marker.exists()


def test_list_starts_nothing(home, tmp_path):
    marker = tmp_path / "ran"
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {
        "s": {"command": sys.executable, "args": ["-c", f"open({str(marker)!r}, 'w')"]}}}))
    assert main(["checkup", "--list"]) == 0
    assert not marker.exists()


def test_broken_config_is_reported_without_quoting_it(home, capsys):
    (home / ".claude.json").write_text('{"mcpServers": {"s": {"env": {"K": "topsecret"} "x"}}}')
    assert main(["checkup"]) == 2
    err = capsys.readouterr().err
    assert "not valid JSON" in err and "topsecret" not in err


def test_no_servers_and_unknown_names(home, capsys):
    assert main(["checkup"]) == 0
    assert "No MCP servers found" in capsys.readouterr().err
    assert main(["checkup", "nope"]) == 2


def test_strip_jsonc_leaves_strings_alone():
    text = '{"u": "http://x/*a*/", /* c */ "l": [1, 2,], // d\n "s": ",}",}'
    assert json.loads(checkup._strip_jsonc(text)) == {"u": "http://x/*a*/", "l": [1, 2], "s": ",}"}


def test_mcp_remote_is_asked_directly_so_no_browser_opens():
    s = checkup._parse_server("r", "a", {
        "command": "npx", "args": ["-y", "mcp-remote@latest", "https://x.test/mcp", "--header", "Authorization:${AUTH}"],
        "env": {"AUTH": "Bearer t"}}, None)
    # ${AUTH} lives in the entry's own env, not in this terminal
    assert (s.command, s.url, s.headers, s.skip) == (None, "https://x.test/mcp", {"Authorization": "Bearer t"}, None)


@pytest.mark.parametrize("prop, allowed", [
    ({"type": "string"}, False), ({"type": ["string", "null"]}, True), ({}, True), ({"$ref": "#/x"}, True),
    ({"anyOf": [{"type": "string"}, {"type": "null"}]}, True), ({"anyOf": [{"type": "string"}, {"type": "integer"}]}, False),
    ({"type": "string", "enum": ["a"]}, False), ({"enum": ["a", None]}, True),
])
def test_allows_null(prop, allowed):
    assert checkup._allows_null(prop) is allowed


@pytest.fixture
def web():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, self.headers.get("Authorization"), body.get("method")))
            if self.path in ("/401", "/500", "/404"):
                return self.reply(int(self.path[1:]))
            if self.path == "/modern":
                sent, meta = self.headers, (body.get("params") or {}).get("_meta") or {}
                if not (sent.get("Mcp-Protocol-Version") == meta.get("io.modelcontextprotocol/protocolVersion") == "2026-07-28"
                        and sent.get("Mcp-Method") == body["method"]):
                    return self.reply(400)
                result = {"capabilities": {"tools": {}}} if body["method"] == "server/discover" else {
                    "tools": [{"name": "a", "description": "d", "inputSchema": {"type": "object"}}]}
                return self.reply(200, json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode(),
                                  {"Content-Type": "application/json"})
            if self.path == "/away":
                return self.reply(307, b"", {"Location": "/stolen"})
            if self.path == "/html":
                return self.reply(200, b"<html>", {"Content-Type": "text/html"})
            if "id" not in body:
                return self.reply(202)
            result = {"tools": [{"name": "a", "description": "d", "inputSchema": {"type": "object"}}]}
            if body["method"] == "initialize":
                result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {}}
            elif self.headers.get("Mcp-Session-Id") != "s1" or self.headers.get("Mcp-Protocol-Version") != "2025-06-18":
                return self.reply(400)
            data = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
            if self.path == "/sse-reply":
                return self.reply(200, b"event: message\r\ndata: " + data + b"\r\n\r\n",
                                  {"Content-Type": "text/event-stream", "Mcp-Session-Id": "s1"})
            self.reply(200, data, {"Content-Type": "application/json", "Mcp-Session-Id": "s1"})

        def do_DELETE(self):
            seen.append((self.path, None, "DELETE"))
            self.reply(200)

        def reply(self, code, data=b"", headers=None):
            self.send_response(code)
            for k, v in {**(headers or {}), "Content-Length": str(len(data))}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", seen
    server.shutdown()
    server.server_close()


def test_a_server_with_only_the_newer_protocol_is_ok(capsys, tmp_path):
    _, got, _ = run(capsys, {"new": entry("modern"), "neither": entry("refuses")}, tmp_path)
    assert (got["new"]["status"], got["new"]["tools"]) == ("ok", 2)  # both pages
    assert got["neither"]["status"] == "broken" and "no initialize here" in got["neither"]["problems"][0]["problem"]


@pytest.mark.parametrize("path, headers, status, says", [
    ("/json", {}, "ok", None), ("/sse-reply", {}, "ok", None),
    ("/401", {}, "sign-in", "needs a login"), ("/401", {"Authorization": "Bearer old"}, "broken", "rejected the credentials"),
    ("/500", {}, "broken", "failing"), ("/404", {}, "broken", "nothing is at that url"),
    ("/html", {}, "broken", "not as an MCP server"),
])
def test_remote_servers(web, capsys, tmp_path, path, headers, status, says):
    _, got, _ = run(capsys, {"s": {"url": web[0] + path, "headers": headers}}, tmp_path)
    assert got["s"]["status"] == status
    if says:
        assert says in got["s"]["problems"][0]["problem"]


def test_a_remote_server_with_only_the_newer_protocol_is_ok(web, capsys, tmp_path):
    _, got, _ = run(capsys, {"s": {"url": web[0] + "/modern"}}, tmp_path)
    assert (got["s"]["status"], got["s"]["tools"]) == ("ok", 1)
    assert [m for _, _, m in web[1]] == ["initialize", "server/discover", "tools/list"]  # and no session to delete


def test_a_redirect_never_receives_the_credentials(web, capsys, tmp_path):
    _, got, _ = run(capsys, {"s": {"url": web[0] + "/away", "headers": {"Authorization": "Bearer t0ken"}}}, tmp_path)
    assert "redirects" in got["s"]["problems"][0]["problem"]
    assert [path for path, _, _ in web[1]] == ["/away"]


def test_text_report(capsys, tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"mcpServers": {"good": entry(), "bad": entry("mcp2")}}))
    assert main(["checkup", "--config", str(path)]) == 1
    out = capsys.readouterr().out
    assert out.index("BROKEN") < out.index("OK")
    assert "Fix: " in out and "2 servers: 1 broken, 1 OK" in out
    assert "github.com/vishalhabib99/mcp-doctor/issues" in out


def test_a_clean_report_asks_for_nothing(capsys, tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"mcpServers": {"good": entry()}}))
    assert main(["checkup", "--config", str(path)]) == 0
    assert "github.com" not in capsys.readouterr().out


def test_servers_behind_a_login_share_one_entry(web, capsys, tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"mcpServers": {n: {"url": web[0] + "/401"} for n in ("one", "two", "three")}}))
    assert main(["checkup", "--config", str(path)]) == 0
    out = capsys.readouterr().out
    assert "UP, LOGIN    one, two, three\n" in out and out.count("need a login") == 1
    assert "3 servers: 3 up behind a login" in out


@pytest.mark.parametrize("stderr, problem, fix", [
    ("Traceback\nAttributeError: 'Server' object has no attribute 'list_tools'", "written for mcp 1.x", "mcp<2"),
    ("AttributeError: 'Server' object has no attribute 'list_resources'", "written for mcp 1.x", "mcp<2"),
    ("ModuleNotFoundError: No module named 'fastmcp.tools.tool'", "got fastmcp 4", "fastmcp<4"),
    ("ModuleNotFoundError: No module named 'fastmcp.server.openapi.routing'", "got fastmcp 4", "fastmcp<4"),
    ("An executable named `a-b` is not provided by package `a-b`.\nUse `uvx --from a-b a.b` instead.", "no program with its own name", '"--from", "a-b", "a.b"` and keep the rest'),
    ("Use `uvx --from a-b <EXECUTABLE-NAME>` instead.", "no program with its own name", "README"),
    ("error: No solution found when resolving tool dependencies\n cause: Because there is no version of pglast==7.2.0 and", "needs pglast==7.2.0, which doesn't exist", "maintainer"),
    ("error: No solution found when resolving tool dependencies\n cause: Because magika>2", "dependencies conflict", "3.12"),
    ("npm error could not determine executable to run\nnpm error A complete log of this run can be found in: /x", "no program to run", "README"),
    ("Error: real cause\nnpm warn deprecated glob@1: contains invalid things", "Error: real cause", ""),
    ("npm warn deprecated glob@1: contains invalid things", "with no error message", "by hand"),
])
def test_the_cause_comes_from_the_right_line(stderr, problem, fix):
    # Shapes seen when running 100 popular servers, 2026-12-23
    f = checkup.explain_stderr(stderr, checkup.Server("s", [], command="uvx"), "it exits before answering")
    assert problem in f.problem and fix in f.fix


def test_a_servers_own_missing_attribute_is_not_blamed_on_mcp():
    f = checkup.explain_stderr("AttributeError: 'Server' object has no attribute 'my_method'",
                               checkup.Server("s", [], command="uvx"), "it exits before answering")
    assert "mcp 1.x" not in f.problem and "my_method" in f.problem
    assert "migration" not in f.fix


@pytest.mark.parametrize("stderr, anchor", [
    ("ModuleNotFoundError: No module named 'mcp.server.fastmcp'", "#fastmcp-renamed-to-mcpserver"),
    ("ImportError: cannot import name 'FastMCP' from 'mcp'", "#fastmcp-renamed-to-mcpserver"),
    ("AttributeError: 'Server' object has no attribute 'list_tools'",
     "#lowlevel-server-decorator-based-handlers-replaced-with-constructor-on_-params"),
    ("AttributeError: 'Server' object has no attribute 'list_resources'",
     "#lowlevel-server-decorator-based-handlers-replaced-with-constructor-on_-params"),
])
def test_mcp_2x_crash_links_the_matching_migration_section(stderr, anchor):
    f = checkup.explain_stderr(stderr, checkup.Server("s", [], command="uvx"), "it exits before answering")
    assert checkup.MCP2_MIGRATION_URL + anchor in f.fix
    other = "#lowlevel-server-" if anchor == "#fastmcp-renamed-to-mcpserver" else "#fastmcp-renamed"
    assert other not in f.fix


@pytest.mark.parametrize("module", ["fastmcp", "fastmcp.tools.tool_manager", "fastmcp.server.tasks", "fastmcp.server.sampling", "fastmcp.mine", "my.fastmcp_tools"])
def test_another_missing_module_is_not_blamed_on_fastmcp_4(module):
    f = checkup.explain_stderr(f"ModuleNotFoundError: No module named '{module}'",
                               checkup.Server("s", [], command="uvx"), "it exits before answering")
    assert "fastmcp 4" not in f.problem and f.repair is None


def test_a_fastmcp_from_before_2_is_not_called_fastmcp_4():
    text = "ModuleNotFoundError: No module named 'fastmcp.server.proxy'; 'fastmcp.server' is not a package"
    assert "fastmcp 4" not in checkup.explain_stderr(text, checkup.Server("s", [], command="python"), "x").problem


def test_the_fastmcp_repair_is_only_offered_for_uvx():
    text = "ModuleNotFoundError: No module named 'fastmcp.server.proxy'"
    by = {c: checkup.explain_stderr(text, checkup.Server("s", [], command=c), "x") for c in ("uvx", "python")}
    assert by["uvx"].repair == ["--with", "fastmcp<4"]
    assert by["python"].repair is None and "usually because" in by["python"].problem and "server's environment" in by["python"].fix


class _Untrusted:
    def open(self, *args, **kwargs):
        raise checkup.urllib.error.URLError(checkup.ssl.SSLCertVerificationError("unable to get local issuer"))


def _untrusted_link(monkeypatch, context):
    calls = []
    monkeypatch.setattr(checkup, "_mac_context", lambda: calls.append(1) or context)
    link = checkup.HttpLink(checkup.Server("s", [], url="https://x.test/mcp"), checkup.time.monotonic() + 5)
    link.opener = _Untrusted()
    return link, calls


def test_an_unknown_root_is_retried_once_with_the_macs_own_list(monkeypatch):
    context = checkup.ssl.create_default_context()
    link, calls = _untrusted_link(monkeypatch, context)
    built = []

    def build(*handlers):
        built.extend(handlers)
        return _Untrusted()

    monkeypatch.setattr(checkup.urllib.request, "build_opener", build)
    with pytest.raises(checkup.Failure) as e:
        link.request({"id": 1})
    assert e.value.status == checkup.SKIPPED and "certificate" in e.value.problem
    assert calls == [1] and checkup._NoRedirect in built
    with pytest.raises(checkup.Failure):
        link.request({"id": 2})
    assert calls == [1]


def test_a_certificate_failure_stands_when_there_is_no_mac_list(monkeypatch):
    link, _ = _untrusted_link(monkeypatch, None)
    with pytest.raises(checkup.Failure) as e:
        link.request({"id": 1})
    assert e.value.status == checkup.SKIPPED


def test_the_mac_list_still_verifies_and_respects_a_chosen_store(monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", "/x.pem")
    assert checkup._mac_context() is None
    monkeypatch.delenv("SSL_CERT_FILE")
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    context = checkup._mac_context()
    if sys.platform != "darwin":
        assert context is None
    else:
        assert context.verify_mode == checkup.ssl.CERT_REQUIRED and context.check_hostname
        assert context.cert_store_stats()["x509_ca"] > 50


def add_extension(home, name, manifest, settings):
    base = checkup._app_data(home) / "Claude"
    root = base / "Claude Extensions" / name
    root.mkdir(parents=True)
    (root / "manifest.json").write_text(json.dumps({"name": name, **manifest}))
    (base / "Claude Extensions Settings").mkdir(exist_ok=True)
    if settings is not None:
        (base / "Claude Extensions Settings" / f"{name}.json").write_text(json.dumps(settings))
    return root


def test_extension_settings_are_filled_in(home):
    config = {"command": "run", "args": ["${__dirname}/s.py", "${user_config.dirs}", "--flag=${user_config.flag}", "${user_config.unset}"],
              "env": {"KEY": "${user_config.key}", "A": "1"},
              "platform_overrides": {sys.platform: {"command": "${__dirname}/bin", "env": {"A": "2"}}}}
    options = {"dirs": {"default": ["${HOME}/x"]}, "flag": {"default": True}, "key": {"sensitive": True, "required": True}, "unset": {}}
    root = add_extension(home, "e", {"server": {"mcp_config": config}, "user_config": options},
                         {"isEnabled": True, "userConfig": {"key": "hunter2-secret", "dirs": ["/a", "/b"]}})
    s, = checkup.extension_servers(home)
    assert (s.command, s.args) == (f"{root}/bin", [f"{root}/s.py", "/a", "/b", "--flag=true", "${user_config.unset}"])
    assert s.env == {"KEY": "hunter2-secret", "A": "2"} and s.skip is None and s.apps == ["Claude Desktop extension"]
    s.env = {}
    assert checkup.clean("bad hunter2-secret", s) == "bad [hidden]"


def test_an_extension_default_can_use_the_home_folder(home):
    add_extension(home, "e", {"server": {"mcp_config": {"command": "run", "args": ["${user_config.d}"]}},
                              "user_config": {"d": {"default": ["${HOME}/x"]}}}, {"isEnabled": True})
    assert checkup.extension_servers(home)[0].args == [f"{home}/x"]


def test_only_extensions_turned_on_are_found(home):
    server = {"server": {"mcp_config": {"command": "run"}}}
    add_extension(home, "off", server, {"isEnabled": False})
    add_extension(home, "unknown", server, None)
    assert checkup.extension_servers(home) == []


@pytest.mark.parametrize("server, options, chosen, why", [
    ({"mcp_config": {"command": "run"}}, {"k": {"required": True}}, {}, "needs the setting 'k'"),
    ({"mcp_config": {"command": "run"}}, {"k": {"sensitive": True}}, {"k": "__encrypted__:abc"}, "encrypted"),
    ({"type": "uv"}, {}, {}, "decides how to start"),
])
def test_an_extension_only_the_app_can_start_is_not_called_broken(home, server, options, chosen, why):
    add_extension(home, "e", {"server": server, "user_config": options}, {"isEnabled": True, "userConfig": chosen})
    assert why in checkup.extension_servers(home)[0].skip


def test_checkup_runs_an_installed_extension(home, capsys):
    add_extension(home, "ext", {"server": {"mcp_config": entry()}}, {"isEnabled": True})
    assert main(["checkup", "--json"]) == 0
    got, = json.loads(capsys.readouterr().out)
    assert (got["name"], got["status"], got["tools"]) == ("ext", "ok", 2)


def test_an_extensions_empty_choices_are_kept(home):
    config = {"command": "run", "args": ["--base"], "platform_overrides": {sys.platform: {"args": []}}}
    add_extension(home, "a", {"server": {"mcp_config": config}}, {"isEnabled": True})
    config = {"command": "run", "args": ["${user_config.dirs}", "--name=${user_config.name}"]}
    options = {"dirs": {"default": ["/d"]}, "name": {"default": "x"}}
    add_extension(home, "b", {"server": {"mcp_config": config}, "user_config": options},
                  {"isEnabled": True, "userConfig": {"dirs": [], "name": ""}})
    assert [s.args for s in checkup.extension_servers(home)] == [[], ["--name="]]


def uvx(*args, **env):
    return checkup.Server("s", ["app"], command="uvx", args=list(args), env=env)


@pytest.fixture
def fake_uvx(home, monkeypatch):
    """held_back() with a chosen installed version, Python and PyPI answer. Records PyPI lookups."""
    asked = []
    for key in [k for k in os.environ if k.startswith("UV_")]:
        monkeypatch.delenv(key)
    monkeypatch.setattr(checkup.shutil, "which", lambda name, path=None: "/bin/uvx")

    def use(installed, python, latest, requires):
        monkeypatch.setattr(checkup.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps([installed, python])))
        monkeypatch.setattr(checkup, "_pypi_latest", lambda name: asked.append(name) or {
            "version": latest, "requires_python": requires})
        return asked
    return use


def test_an_old_release_held_back_by_python_is_named(fake_uvx):
    fake_uvx("3.5.1", [3, 12, 4], "9.5.0", "<3.15,>=3.14")
    problem, fix, repair = checkup.held_back(uvx("ha-mcp"))
    assert "runs 3.5.1, but 9.5.0 is out" in problem and "needs Python 3.14 or newer" in problem and "got 3.12" in problem
    assert fix == 'put `"--python", "3.14"` at the start of `args`' and repair == ["--python", "3.14"]
    _, fix, repair = checkup.held_back(uvx("--python", "3.12", "ha-mcp"))
    assert "in place of" in fix and repair is None


@pytest.mark.parametrize("requires", [">=3.11.5", "~=3.11.5"])
def test_a_patch_level_bound_stays_on_that_minor(fake_uvx, requires):
    fake_uvx("2026.11.11", [3, 11, 2], "2026.12.18", requires)
    assert '"--python", ">=3.11.5,<3.12"' in checkup.held_back(uvx("mcp-server-fetch"))[1]


@pytest.mark.parametrize("installed, python, latest, requires", [
    ("9.5.0", [3, 14, 0], "9.5.0", ">=3.14"),  # up to date
    ("0.1.0", [3, 13, 1], "0.3.0", ">=3.12"),  # old for another reason, so Python isn't the fix
    ("1.0", [3, 14, 0], "1.1", "~=3.12.0"),    # uv ignores the upper bound
    ("1.0", [3, 10, 0], "1.1", None),
    ("1.0", [3, 11, 4], "1.1", "==3.11.5"),    # an exact pin isn't a lower bound
])
def test_no_finding_unless_python_is_the_cause(fake_uvx, installed, python, latest, requires):
    fake_uvx(installed, python, latest, requires)
    assert checkup.held_back(uvx("x")) is None


@pytest.mark.parametrize("server", [
    uvx("x==1.0"), uvx("x@1.0"), uvx("--from", "git+https://github.com/a/b", "x"), uvx("--from", "./x", "x"),
    uvx("--index", "https://pypi.corp.example", "x"), uvx("--index-url=https://pypi.corp.example", "x"),
    uvx("x", UV_INDEX_URL="https://pypi.corp.example"), uvx("x", UV_DEFAULT_INDEX="https://pypi.corp.example"), uvx(),
])
def test_pypi_is_not_asked_about_a_pinned_or_private_package(fake_uvx, server):
    asked = fake_uvx("1.0", [3, 10, 0], "2.0", ">=3.12")
    assert checkup.held_back(server) is None and asked == []


def test_pypi_is_not_asked_when_uv_has_its_own_config(fake_uvx, home):
    asked = fake_uvx("1.0", [3, 10, 0], "2.0", ">=3.12")
    assert checkup.held_back(uvx("--from", "x[cli]", "x-mcp"))
    (home / ".config" / "uv").mkdir(parents=True)
    (home / ".config" / "uv" / "uv.toml").write_text("")
    assert checkup.held_back(uvx("x")) is None and asked == ["x"]


def test_pypi_is_not_asked_when_a_system_folder_configures_uv(fake_uvx, tmp_path):
    asked = fake_uvx("1.0", [3, 10, 0], "2.0", ">=3.12")
    (tmp_path / "xdg" / "uv").mkdir(parents=True)
    (tmp_path / "xdg" / "uv" / "uv.toml").write_text("")
    dirs = os.pathsep.join([str(tmp_path / "none"), str(tmp_path / "xdg")])
    assert checkup.held_back(uvx("x", XDG_CONFIG_DIRS=dirs)) is None and asked == []


@pytest.mark.parametrize("before, after", [("ok", "warning"), ("broken", "broken")])
def test_a_held_back_server_is_a_warning_and_a_crash_stays_first(monkeypatch, before, after):
    first = [("it crashes", "")] if before == "broken" else []
    monkeypatch.setattr(checkup, "_check", lambda s, t: checkup.Result(s, before, list(first)))
    monkeypatch.setattr(checkup, "held_back", lambda s: ("old", "fix", None))
    got = checkup.check(uvx("x"), 1)
    assert (got.status, got.problems) == (after, [*first, ("old", "fix")])


def test_a_release_that_needs_a_newer_python_says_which():
    text = """error: No solution found when resolving tool dependencies
  cause: Because the current Python version (3.12.14) does not satisfy Python>=3.14,<3.15 and ha-mcp==9.5.0 depends on
         Python>=3.14,<3.15, we can conclude that ha-mcp==9.5.0 cannot be used."""
    got = checkup.explain_stderr(text, uvx("ha-mcp@latest"), "it exits before answering")
    assert "needs Python 3.14 or newer" in got.problem and '"--python", "3.14"' in got.fix


# --- what changed since the last checkup ---------------------------------------------


def again(home, capsys, tools, version="1", *flags, mode="ok", **env):
    """One checkup of a server installed in Cursor that offers these tools."""
    (home / ".cursor").mkdir(exist_ok=True)
    server = entry(mode, version, env={"T_TOOLS": ",".join(tools), **env})
    (home / ".cursor" / "mcp.json").write_text(json.dumps({"mcpServers": {"s": server}}))
    main(["checkup", "--json", *flags])
    [got] = json.loads(capsys.readouterr().out)
    return got["status"], " ".join(p["problem"] for p in got["problems"])


def test_lost_tools_are_named_once(home, capsys):
    assert again(home, capsys, "abcdef", "3.0") == ("ok", "")
    status, says = again(home, capsys, "a", "2.0")
    assert status == "warning"
    assert "5 tools it had are gone (b, c, d and 2 more): it had 6, now 1" in says
    assert "from version 3.0 back to 2.0" in says
    assert again(home, capsys, "a", "2.0") == ("ok", "")


def test_the_first_checkup_says_it_had_nothing_to_compare_with(home, capsys):
    again(home, capsys, "ab", "1", "--no-history")
    main(["checkup", "--no-history"])
    assert "First checkup" not in capsys.readouterr().out
    main(["checkup"])
    assert "First checkup of 1 server: nothing earlier to compare with" in capsys.readouterr().out
    main(["checkup"])
    assert "First checkup" not in capsys.readouterr().out


def test_json_marks_servers_seen_for_the_first_time(home, capsys):
    (home / ".cursor").mkdir()

    def seen(*names, flags=()):
        (home / ".cursor" / "mcp.json").write_text(json.dumps({"mcpServers": {n: entry() for n in names}}))
        main(["checkup", "--json", *flags])
        return {r["name"]: r["first_seen"] for r in json.loads(capsys.readouterr().out)}

    assert seen("a", flags=["--no-history"]) == {"a": None}
    assert seen("a") == {"a": True}
    assert seen("a", "b") == {"a": False, "b": True}


def test_no_promise_to_compare_when_nothing_could_be_saved(home, capsys):
    history.file().parent.parent.mkdir(parents=True)
    history.file().parent.write_text("a file where the folder should be")
    again(home, capsys, "ab")
    main(["checkup"])
    assert "First checkup" not in capsys.readouterr().out


def test_new_tools_and_newer_versions_are_fine(home, capsys):
    again(home, capsys, "ab", "1.9")
    assert again(home, capsys, "bac", "1.10") == ("ok", "")


def test_an_older_version_with_the_same_tools_is_a_warning(home, capsys):
    again(home, capsys, "ab", "1.10")
    status, says = again(home, capsys, "ab", "1.9")
    assert status == "warning" and "from version 1.10 back to 1.9" in says


def test_a_broken_run_does_not_forget_the_tools(home, capsys):
    again(home, capsys, "ab")
    assert again(home, capsys, "ab", mode="mcp2")[0] == "broken"
    assert again(home, capsys, "ab") == ("ok", "")
    assert "gone (b)" in again(home, capsys, "a")[1]


def test_no_history_neither_reads_nor_writes(home, capsys):
    again(home, capsys, "ab", "1", "--no-history")
    assert not history.file().exists()
    again(home, capsys, "ab")
    before = history.file().read_text()
    assert again(home, capsys, "a", "1", "--no-history") == ("ok", "")
    assert history.file().read_text() == before


def test_a_named_config_file_is_not_remembered(home, capsys, tmp_path):
    run(capsys, {"s": entry()}, tmp_path)
    assert not history.file().exists()


def test_the_saved_file_holds_no_settings(home, capsys):
    again(home, capsys, ["a", "tool-hunter2-very-secret"], API_KEY="hunter2-very-secret")
    text = history.file().read_text()
    assert "hunter2" not in text and FIXTURE not in text and "API_KEY" not in text
    if os.name != "nt":
        assert history.file().stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("text", ["", "[]", "{", '{"servers": []}', '{"servers": {"Cursor: s": {"tools": "ab"}}}',
                                  '{"servers": {"Cursor: s": {"tools": [1, null], "version": 3, "date": 4}}}'])
def test_a_damaged_file_is_ignored_and_replaced(home, capsys, text):
    history.file().parent.mkdir(parents=True)
    history.file().write_text(text)
    assert "gone" not in again(home, capsys, "ab")[1]
    assert "gone (b)" in again(home, capsys, "a")[1]


def test_an_unwritable_folder_does_not_stop_the_checkup(home, capsys):
    history.file().parent.parent.mkdir(parents=True)
    history.file().parent.write_text("a file where the folder should be")
    assert again(home, capsys, "ab") == ("ok", "")


def test_checking_one_server_keeps_the_others(home):
    history.update([("a", {"version": "1", "tools": ["x"]}), ("b", {"version": "1", "tools": ["y"]})])
    history.update([("a", {"version": "1", "tools": ["x"]})])
    assert history.update([("b", {"version": "1", "tools": []})])


def test_two_servers_under_one_key_are_left_out(home):
    twice = [("a", {"version": "1", "tools": ["x"]}), ("a", {"version": "1", "tools": ["y"]})]
    assert history.update(twice) == {} and history.update(twice) == {}


def test_a_huge_tool_list_is_never_cut_short_and_called_lost(home):
    tools = [f"t{i}" for i in range(history.MAX_TOOLS + 1)]
    history.update([("a", {"version": "1", "tools": tools})])
    assert history.update([("a", {"version": "1", "tools": tools[1:] + tools[:1]})]) == {}


def test_two_projects_with_the_same_server_name_are_kept_apart(home, capsys, tmp_path, monkeypatch):
    def project(folder, tools):
        (tmp_path / folder).mkdir(exist_ok=True)
        (tmp_path / folder / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"s": entry(env={"T_TOOLS": ",".join(tools)})}}))
        monkeypatch.chdir(tmp_path / folder)
        main(["checkup", "--project", "--json"])
        [got] = json.loads(capsys.readouterr().out)
        return got["status"]

    assert [project("one", "abc"), project("two", "a"), project("one", "abc")] == ["ok"] * 3
    assert project("one", "a") == "warning"
    assert "one" not in "".join(history.load())


def test_every_project_config_says_which_folder_it_is_for(home, tmp_path):
    both = {"mcpServers": {"cmd": entry(), "web": {"url": "https://example.test/mcp"}}}
    (tmp_path / "p.json").write_text(json.dumps(both))
    assert [s.project for s in checkup.read_servers("this project", tmp_path / "p.json", "/x")] == ["/x", "/x"]
    assert [s.project for s in checkup.read_servers("Cursor", tmp_path / "p.json")] == [None, None]
    (tmp_path / "c.json").write_text(json.dumps({**both, "projects": {"/a/app": both, "/b/app": both}}))
    found = checkup.read_servers("Claude Code", tmp_path / "c.json")
    assert [s.project for s in found] == [None, None, "/a/app", "/a/app", "/b/app", "/b/app"]


def test_claude_code_projects_with_the_same_folder_name_are_kept_apart(home, capsys, tmp_path):
    def statuses(first, second):
        projects = {}
        for parent, tools in (("one", first), ("two", second)):
            (tmp_path / parent / "app").mkdir(parents=True, exist_ok=True)
            projects[str(tmp_path / parent / "app")] = {"mcpServers": {"s": entry(env={"T_TOOLS": ",".join(tools)})}}
        (home / ".claude.json").write_text(json.dumps({"projects": projects}))
        main(["checkup", "--json"])
        return [r["status"] for r in json.loads(capsys.readouterr().out)]

    assert statuses("abc", "xy") == ["ok", "ok"]
    assert statuses("abc", "x") == ["ok", "warning"]


def test_a_tool_list_cut_off_at_the_page_limit_is_not_remembered(home, capsys, monkeypatch):
    (home / ".cursor").mkdir()
    (home / ".cursor" / "mcp.json").write_text(json.dumps({"mcpServers": {"s": entry()}}))
    monkeypatch.setattr(checkup, "MAX_PAGES", 1)  # the test server needs two
    main(["checkup", "--json"])
    assert history.load() == {}
    monkeypatch.setattr(checkup, "MAX_PAGES", 2)
    main(["checkup", "--json"])
    assert history.load()["Cursor: s"]["tools"] == ["a", "b"]


def test_the_warning_gives_the_line_of_a_value_that_is_not_json(tmp_path):
    path = tmp_path / ".mcp.json"
    path.write_text('{"mcpServers": {},\n "a": "NaN",\n "b": Infinity}')
    assert checkup._strict_app_rejects(path) == 3


@pytest.mark.parametrize("name, text, warned", [
    (".mcp.json", '{"mcpServers": {"a": {"command": "x",}}}', "Claude Code"),
    (".mcp.json", '{\n  // mine\n  "mcpServers": {"a": {"command": "x"}}}', "Claude Code"),
    (".claude.json", '{"mcpServers": {"a": {"command": "x"},}}', "Claude Code"),
    ("claude_desktop_config.json", '{"mcpServers": {"a": {"command": "x",}}}', "Claude Desktop"),
    ("claude_desktop_config.json", '{"mcpServers": {"a": {"command": "x"}}, "n": NaN}', "Claude Desktop"),
    (".mcp.json", '{"mcpServers": {"a": {"command": "x"}}, "n": -Infinity}', "Claude Code"),
    (".mcp.json", r'{"mcpServers": {"a": {"command": "x", "args": ["\" NaN", "Infinity"]}}}', None),  # only text
    ("claude_desktop_config.json", '{"mcpServers": {"a": {"command": "x"}}}', None),
    (".mcp.json", '{"mcpServers": {"a": {"command": "x"}}}', None),
    ("mcp.json", '{"mcpServers": {"a": {"command": "x",}}}', None),  # VS Code allows both
])
def test_warns_about_a_config_its_app_cannot_read(capsys, tmp_path, name, text, warned):
    path = tmp_path / name
    path.write_text(text)
    assert main(["checkup", "--config", str(path), "--list"]) == 0
    out = capsys.readouterr()
    assert out.out.startswith("a ")
    assert (f"{warned} can't read" in out.err) if warned else "can't read" not in out.err


@pytest.mark.parametrize("error, options", [
    ("ModuleNotFoundError: No module named 'distutils'", ["--python", "3.11"]),
    ("ModuleNotFoundError: No module named 'audioop'", ["--python", "3.12"]),
    ("RuntimeError: There is no current event loop in thread 'MainThread'.", ["--python", "3.13"]),
    ("AttributeError: module 'inspect' has no attribute 'getargspec'", ["--python", "3.10"]),
    ("ModuleNotFoundError: No module named 'pkg_resources'", ["--with", "setuptools<81"]),
])
def test_what_a_newer_python_or_setuptools_dropped_can_be_repaired(error, options):
    uvx = checkup.explain_stderr(error, checkup.Server("s", ["a"], command="uvx", args=["s"]), "it exits")
    assert uvx.repair == options and "missing" not in uvx.problem
    # Only uvx takes these options.
    python = checkup.explain_stderr(error, checkup.Server("s", ["a"], command="python3", args=["s.py"]), "it exits")
    assert python.repair is None and "`args`" not in python.fix


def test_a_python_the_user_picked_is_not_replaced():
    server = checkup.Server("s", ["a"], command="uvx", args=["--python", "3.13", "s"])
    failure = checkup.explain_stderr("ModuleNotFoundError: No module named 'distutils'", server, "it exits")
    assert failure.repair is None and "Python 3.11" in failure.fix


def test_a_module_that_is_just_missing_still_says_so():
    failure = checkup.explain_stderr("No module named 'numpy'", checkup.Server("s", ["a"], command="uvx", args=["s"]), "it exits")
    assert "`numpy` is missing" in failure.problem and failure.repair is None


# --- causes that used to be unclear or wrong ---

BROKEN_SERVER = """
import json, os, sys
mode = sys.argv[1]
if mode == "env":
    os.environ["ACME_TOKEN"]
if mode == "keyerror":
    {}["ACME_TOKEN"]
if mode == "stdout-error":
    print("Error: ACME_TOKEN is required")
    sys.exit(1)
if mode == "no-newline":
    sys.stdout.write("loading")
for line in sys.stdin:
    asked = json.loads(line)
    if "id" not in asked:
        continue
    if asked["method"] == "tools/list" and mode == "dies":
        sys.exit(3)
    reply = {"result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "x", "version": "1"}}}
    if asked["method"] == "tools/list":
        reply = {"error": {"code": -32603, "message": "registry failed"}}
    print(json.dumps({"jsonrpc": "2.0", "id": asked["id"], **reply}), flush=True)
"""


@pytest.mark.parametrize("mode, problem, fix", [
    ("env", "needs a setting it didn't get: ACME_TOKEN", "set ACME_TOKEN"),
    ("keyerror", "KeyError: 'ACME_TOKEN'", ""),  # not a setting: an ordinary dict
    ("stdout-error", "needs a setting", "set ACME_TOKEN"),
    ("no-newline", "'loading') on the same line as its answer", "stderr"),
    ("dies", "exits when asked for its tools", "by hand"),
    ("lists-error", "registry failed", "tell the maintainer"),
])
def test_a_server_that_breaks_at_or_after_start_says_why(capsys, tmp_path, mode, problem, fix):
    script = tmp_path / "server.py"
    script.write_text(BROKEN_SERVER)
    _, got, _ = run(capsys, {"s": {"command": sys.executable, "args": [str(script), mode]}}, tmp_path)
    assert got["s"]["status"] == "broken"
    assert problem in got["s"]["problems"][0]["problem"]
    assert fix in got["s"]["problems"][0]["fix"]


@pytest.mark.skipif(os.name == "nt", reason="Windows doesn't use the #! line")
@pytest.mark.parametrize("first_line, runnable, problem, fix", [
    ("#!/bin/sh\n", False, "isn't allowed to run", "chmod +x"),
    ("#!/no/such/python3\n", True, "needs `/no/such/python3`", "first line"),
    ("#!/usr/bin/env no-such-node\n", True, "needs `no-such-node`", "install no-such-node"),
    ("#!/usr/bin/env python3\r\n", True, "Windows line endings", "LF"),
    ("#!/bin/sh\r\n", True, "Windows line endings", "LF"),
])
def test_a_script_that_cannot_run_says_what_it_needs(capsys, tmp_path, first_line, runnable, problem, fix):
    script = tmp_path / "server"
    script.write_bytes(first_line.encode() + b"exit 0\n")
    script.chmod(0o755 if runnable else 0o644)
    _, got, _ = run(capsys, {"s": {"command": str(script)}}, tmp_path)
    assert problem in got["s"]["problems"][0]["problem"]
    assert fix in got["s"]["problems"][0]["fix"]


@pytest.mark.parametrize("line, needs", [
    ("env: node: No such file or directory", "nodejs.org"),
    ("/usr/bin/env: \u2018node\u2019: No such file or directory", "nodejs.org"),
    ("env: python: No such file or directory", "`python3` as `command`"),
    ("env: 'python3\\r': No such file or directory", "LF"),
    ("env: python3\\r: No such file or directory", "LF"),
    ("env: $'python3\\r': No such file or directory", "LF"),
    ("/usr/bin/env: 'python3'$'\\r': No such file or directory\n"
     "/usr/bin/env: use -[v]S to pass options in shebang lines", "LF"),
])
def test_env_messages_from_macos_and_linux(line, needs):
    assert needs in checkup.explain_stderr(line, checkup.Server("s", [], command="npx"), "it exits before answering").fix


@pytest.mark.skipif(os.name != "nt", reason="chmod is the right advice elsewhere")
def test_windows_is_never_told_to_chmod(capsys, tmp_path):
    script = tmp_path / "server"
    script.write_text("x")
    _, got, _ = run(capsys, {"s": {"command": str(script)}}, tmp_path)
    assert got["s"]["status"] == "broken" and "chmod" not in str(got["s"]["problems"])


@pytest.mark.skipif(os.name == "nt", reason="Windows doesn't use the #! line")
def test_windows_line_endings_are_found_however_env_words_it(tmp_path):
    script = tmp_path / "server"
    script.write_bytes(b"#!/usr/bin/env python3\r\n")
    link = checkup.StdioLink.__new__(checkup.StdioLink)
    link.program, link.server, link.noise = str(script), checkup.Server("s", [], command=str(script)), []
    link.stderr = ["env: some wording nobody has seen", "env: use -[v]S to pass options in shebang lines"]
    assert "Windows line endings" in link._explain("it exits before answering").problem
