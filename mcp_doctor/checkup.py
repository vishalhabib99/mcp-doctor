"""`mcp-doctor checkup`: check the MCP servers already installed on this machine.

Reads the config files of the apps that launch MCP servers, starts each server the
way the app would, does the handshake, lists its tools, and says which ones are
broken and what to do about it. It never calls a tool.

Standard library only, so it runs from a bare install. Three safety rules:
- a config inside the current folder (.mcp.json and friends) can come from a cloned
  repo, so its servers are listed but not started unless `--project` is given;
- values from env, headers and secret-looking arguments are removed from all output;
- text a server sends us is untrusted, so control characters are stripped before printing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import re
import shlex
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from mcp_doctor import history

PROTOCOL_VERSION = "2025-06-18"
MODERN_VERSION = "2026-07-28"  # no handshake; every request says who is asking
DEFAULT_TIMEOUT = 60.0
MAX_PAGES = 50
MAX_BODY = 20_000_000

BROKEN, WARN, SIGN_IN, SKIPPED, OK = "broken", "warning", "sign-in", "not-checked", "ok"
ORDER = (BROKEN, WARN, SIGN_IN, SKIPPED, OK)


@dataclass
class Server:
    name: str
    apps: list[str]
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    sse: bool = False
    skip: str | None = None  # why it can't be checked, decided from the config alone
    secrets: list[str] = field(default_factory=list)  # settings marked sensitive, hidden from the output
    project: str | None = None  # the folder it was set up for, if only for one

    def key(self):
        return (self.command, tuple(self.args), tuple(sorted(self.env.items())), self.cwd,
                self.url, tuple(sorted(self.headers.items())), self.skip)


@dataclass
class Result:
    server: Server
    status: str
    problems: list[tuple[str, str]] = field(default_factory=list)  # (what is wrong, fix)
    tools: int | None = None
    tokens: int | None = None
    seconds: float | None = None
    listed: list[dict] = field(default_factory=list)  # the definitions themselves, for `mcp-doctor slim`
    version: str | None = None  # the one the server reports
    complete: bool = True  # False when the tool list was cut off at MAX_PAGES
    first_seen: bool | None = None  # True when no earlier checkup could be compared; None when history wasn't used
    repair: list[str] | None = None  # options that may fix it, to add in front of `args`
    npx_copy: str | None = None  # the id of npx's saved copy, when a fresh one may fix it


# --- finding the configs -----------------------------------------------------------


def _strip_jsonc(text: str) -> str:
    """Drop // and /* */ comments and trailing commas, leaving strings alone."""
    token = r'"(?:\\.|[^"\\])*"'
    text = re.sub(token + r"|//[^\n]*|/\*.*?\*/", lambda m: m[0] if m[0][0] == '"' else " ", text, flags=re.S)
    return re.sub(token + r"|,(?=\s*[}\]])", lambda m: m[0] if m[0][0] == '"' else "", text)


def _app_data(home: Path) -> Path:
    if sys.platform == "darwin":
        return home / "Library" / "Application Support"
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
    return Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")


def _zed_settings(home: Path) -> Path:
    """Zed keeps its settings in ~/.config/zed on macOS too, not in Application Support.
    On Linux it follows XDG_CONFIG_HOME, and on Windows it uses %APPDATA%\\Zed.
    https://github.com/zed-industries/zed/blob/main/docs/src/configuring-zed.md#user-settings"""
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming") / "Zed" / "settings.json"
    base = home / ".config" if sys.platform == "darwin" else Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    return base / "zed" / "settings.json"


def user_configs(home: Path) -> list[tuple[str, Path]]:
    app_data = _app_data(home)
    return [
        ("Claude Code", Path(os.environ.get("CLAUDE_CONFIG_DIR") or home) / ".claude.json"),
        ("Claude Desktop", app_data / "Claude" / "claude_desktop_config.json"),
        ("Cursor", home / ".cursor" / "mcp.json"),
        ("VS Code", app_data / "Code" / "User" / "mcp.json"),
        ("Windsurf", home / ".codeium" / "windsurf" / "mcp_config.json"),
        ("Kiro", home / ".kiro" / "settings" / "mcp.json"),
        ("Gemini CLI", home / ".gemini" / "settings.json"),
        ("Codex", Path(os.environ.get("CODEX_HOME") or home / ".codex") / "config.toml"),
        ("Cline", Path(os.environ.get("CLINE_MCP_SETTINGS_PATH")
                       or home / ".cline" / "data" / "settings" / "cline_mcp_settings.json")),
        ("GitHub Copilot CLI", home / ".copilot" / "mcp-config.json"),
        ("Zed", _zed_settings(home)),
    ]


def project_configs(folder: Path) -> list[tuple[str, Path]]:
    return [
        ("this project", folder / ".mcp.json"),
        ("this project, Cursor", folder / ".cursor" / "mcp.json"),
        ("this project, VS Code", folder / ".vscode" / "mcp.json"),
    ]


def _load(path: Path) -> dict:
    return _parse_config(path.read_text(encoding="utf-8-sig"), path.suffix)


# Configs whose app takes no comments or trailing commas, unlike VS Code. Add an app only once that's confirmed.
STRICT_JSON = {".mcp.json": "Claude Code", ".claude.json": "Claude Code", "claude_desktop_config.json": "Claude Desktop"}


def _strict_app_rejects(path: Path) -> int | None:
    """The line where the app that owns this config stops reading it."""
    text = path.read_text(encoding="utf-8-sig")
    if path.name not in STRICT_JSON or not text.strip():
        return None
    try:
        json.loads(text)
    except json.JSONDecodeError as e:
        return e.lineno
    # Python reads these three values, but they aren't JSON. Strings are matched first, to skip them.
    for m in re.finditer(r'"(?:\\.|[^"\\])*"|(NaN|-?Infinity)', text):
        if m[1]:
            return text.count("\n", 0, m.start()) + 1
    return None


def _parse_config(text: str, suffix: str) -> dict:
    if suffix == ".toml":
        try:
            import tomllib
        except ImportError:
            raise ValueError("reading it needs Python 3.11 or newer") from None
        data = tomllib.loads(text)
    elif not text.strip():
        return {}
    else:
        try:
            data = json.loads(text)
        except ValueError:
            data = json.loads(_strip_jsonc(text))
    if not isinstance(data, dict):
        raise ValueError("expected an object at the top level")
    return data


class _Unset(Exception):
    pass


def _expand(value: str, cwd: str | None, own: dict | None = None, given: dict | None = None) -> str:
    def sub(m):
        name, default = m["name"], m["default"]
        if given and name in given:
            return given[name]
        if own and name in own:  # set by this entry's own env, so the program expands it
            return m[0]
        if name == "userHome":
            return str(Path.home())
        if name in ("workspaceFolder", "CLAUDE_PROJECT_DIR") and cwd:
            return cwd
        if name.startswith("input:"):
            raise _Unset(f"the app asks you for '{name[6:]}' when it starts this server")
        if name.startswith("user_config."):
            raise _Unset(f"the plugin asks you for '{name[12:]}' when you turn it on")
        name = name[4:] if name.startswith("env:") else name
        found = os.environ.get(name)
        if found is None or (found == "" and default is not None):
            if default is None:
                raise _Unset(f"the config uses ${{{name}}}, which isn't set in this terminal")
            return default
        return found

    return re.sub(r"\$\{(?P<name>[A-Za-z_][\w:.-]*?)(?::-(?P<default>[^}]*))?\}", sub, value)


def _str_map(value) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(k): str(v) for k, v in value.items() if v is not None}


def _flat_cline(raw: dict) -> dict:
    """`cline mcp add` nests the command or url under `transport`. A remote entry that
    names no type is SSE in Cline, and older entries say `transportType`."""
    if isinstance(raw.get("transport"), dict):
        raw = {**raw, **raw["transport"]}
    return {**raw, "type": raw.get("type") or raw.get("transportType") or "sse"}


def _parse_server(name: str, app: str, raw, cwd: str | None, given: dict | None = None) -> Server:
    """`given` holds the variables a plugin's servers get from Claude Code."""
    def expand(value: str, own: dict | None = None) -> str:
        return _expand(value, cwd, own, given)

    server = Server(name=name, apps=[app])
    if not isinstance(raw, dict):
        server.skip = "its config entry isn't an object"
        return server
    if app == "Cline":
        raw = _flat_cline(raw)
    if raw.get("disabled") is True or raw.get("enabled") is False:
        server.skip = "turned off in the config"
        return server
    try:
        raw_args = raw.get("args")
        url = raw.get("url") or raw.get("httpUrl") or raw.get("serverUrl")
        if raw.get("command"):
            server.command = os.path.expanduser(expand(str(raw["command"])))
            server.args = [expand(str(a), _str_map(raw.get("env"))) for a in raw_args] if isinstance(raw_args, list) else []
            server.env = {**(given or {}), **{k: expand(v) for k, v in _str_map(raw.get("env")).items()}}
            server.cwd = expand(str(raw["cwd"])) if raw.get("cwd") else cwd
            _unwrap_mcp_remote(server)
        elif url:
            server.url = expand(str(url))
            headers = {**_str_map(raw.get("headers")), **_str_map(raw.get("http_headers"))}
            for header, var in _str_map(raw.get("env_http_headers")).items():
                headers[header] = "${" + var + "}"
            if raw.get("bearer_token_env_var"):
                headers["Authorization"] = "Bearer ${" + str(raw["bearer_token_env_var"]) + "}"
            server.headers = {k: expand(v) for k, v in headers.items()}
            server.sse = raw.get("type") == "sse"
        else:
            server.skip = "its config entry has no command or url"
    except _Unset as e:
        server.skip = str(e)
    if server.url and not server.url.lower().startswith(("http://", "https://")):
        server.skip = "its url isn't http or https"
    return server


def _unwrap_mcp_remote(server: Server) -> None:
    """`npx mcp-remote URL` opens a browser window to sign in. Ask the URL directly instead."""
    at = next((i for i, a in enumerate(server.args) if re.fullmatch(r"mcp-remote(@.+)?", a)), None)
    if at is None:
        return
    rest = server.args[at + 1:]
    url = next((a for a in rest if a.startswith(("http://", "https://"))), None)
    if url is None:
        return
    for flag, value in zip(rest, rest[1:]):
        if flag == "--header" and ":" in value:
            header, _, text = value.partition(":")
            text = re.sub(r"\$\{(\w+)\}", lambda m: server.env.get(m[1], m[0]), text)
            server.headers[header.strip()] = text.strip()
    server.url, server.command, server.args, server.env = url, None, [], {}


def read_servers(app: str, path: Path, cwd: str | None = None) -> list[Server]:
    data = _load(path)
    found = []
    # Zed lists its servers under context_servers in settings.json.
    for table in ("mcpServers", "servers", "mcp_servers", "context_servers"):
        entries = data.get(table)
        if isinstance(entries, dict):
            found += [_parse_server(str(n), app, raw, cwd) for n, raw in entries.items()]
    for server in found:
        server.project = cwd
    # Claude Code keeps servers added for one folder under projects.<folder>.
    projects = data.get("projects")
    if app == "Claude Code" and isinstance(projects, dict):
        for folder, project in projects.items():
            entries = project.get("mcpServers") if isinstance(project, dict) else None
            if isinstance(entries, dict):
                label = f"Claude Code in {Path(folder).name or folder}"
                for n, raw in entries.items():
                    server = _parse_server(str(n), label, raw, folder)
                    server.project = str(folder)
                    found.append(server)
    return found


def _read_optional(path: Path) -> dict:
    try:
        return _load(path)
    except (OSError, ValueError):
        return {}


def _plugin_entries(root: Path) -> dict:
    """A plugin lists servers in .mcp.json, with or without the mcpServers wrapper, or in
    its manifest, as an object, a path to a file, or a list of either."""
    entries: dict = {}

    def add(source, depth=0):
        if isinstance(source, list) and depth == 0:
            for item in source:
                add(item, 1)
        elif isinstance(source, str):
            path = (root / source.replace("${CLAUDE_PLUGIN_ROOT}", ".")).resolve()
            if root.resolve() in path.parents:
                add(_read_optional(path), 1)
        elif isinstance(source, dict):
            wrapped = source.get("mcpServers")
            entries.update(wrapped if isinstance(wrapped, dict) else source)

    add(_read_optional(root / ".mcp.json"))
    add(_read_optional(root / ".claude-plugin" / "plugin.json").get("mcpServers"))
    return entries


def plugin_servers(home: Path) -> list[Server]:
    """Servers that come with the Claude Code plugins installed here and turned on."""
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude")
    plugins: list[tuple[str, Path, str | None]] = []
    installed = _read_optional(config / "plugins" / "installed_plugins.json").get("plugins")
    for plugin, installs in (installed.items() if isinstance(installed, dict) else ()):
        for install in installs if isinstance(installs, list) else ():
            if not isinstance(install, dict) or not install.get("installPath"):
                continue
            project = install.get("projectPath")
            settings = [config / "settings.json"]
            if project:
                settings += [Path(project) / ".claude" / n for n in ("settings.json", "settings.local.json")]
            state = None
            for path in settings:  # the most specific file that mentions the plugin wins
                enabled = _read_optional(path).get("enabledPlugins")
                if isinstance(enabled, dict) and plugin in enabled:
                    state = enabled[plugin]
            # Installing writes `true` here. No entry can mean a plugin that is off by default,
            # so only an explicit yes counts.
            if state is True:
                plugins.append((plugin, Path(install["installPath"]), project))
    # Plugins turned on in a claude.ai account are copied here.
    choices = _read_optional(config / "settings.json").get("enabledPlugins")
    choices = choices if isinstance(choices, dict) else {}
    for root in sorted((config / "plugins" / "synced").glob("*/*/")):
        name = re.sub(r"~g\d+$", "", root.name)
        chosen = [on for plugin, on in choices.items() if plugin.split("@")[0] == name]
        by_default = _read_optional(root / ".claude-plugin" / "plugin.json").get("defaultEnabled") is not False
        if False not in chosen and (by_default or True in chosen):
            plugins.append((name, root, None))
    found = []
    for plugin, root, project in plugins:
        given = {"CLAUDE_PLUGIN_ROOT": str(root),
                 "CLAUDE_PLUGIN_DATA": str(config / "plugins" / "data" / re.sub(r"[^\w-]", "-", plugin))}
        for name, raw in _plugin_entries(root).items():
            # Some plugins ship blank entries for services the user connects elsewhere.
            if isinstance(raw, dict) and any(raw.get(k) for k in ("command", "url", "httpUrl", "serverUrl")):
                server = _parse_server(str(name), f"{plugin.split('@')[0]} plugin", raw, project, given)
                if server.command and not any("CLAUDE_PLUGIN" in str(v) for v in (raw.get("command"), raw.get("args"), raw.get("env"))):
                    # It doesn't use the plugin's own folder, so two plugins can share one start.
                    server.env = {k: v for k, v in server.env.items() if k not in given}
                found.append(server)
    return found


def _extension_server(root: Path, manifest: dict, chosen: dict, home: Path) -> Server:
    """Fill in an extension's start command the way the MCPB reference code does."""
    server = Server(name=str(manifest.get("name") or root.name), apps=["Claude Desktop extension"])
    config = manifest["server"].get("mcp_config") if isinstance(manifest.get("server"), dict) else None
    if not isinstance(config, dict) or not config.get("command"):
        server.skip = "Claude Desktop decides how to start this extension"
        return server
    override = config.get("platform_overrides")
    override = override.get(sys.platform) if isinstance(override, dict) else None
    override = override if isinstance(override, dict) else {}
    command, args = override.get("command") or config["command"], config.get("args")
    if isinstance(override.get("args"), list):  # an empty list is a choice too
        args = override["args"]
    env = {**_str_map(config.get("env")), **_str_map(override.get("env"))}

    values: dict = {"__dirname": str(root), "pathSeparator": os.sep, "/": os.sep, "HOME": str(home),
                    **{d.upper(): str(home / d) for d in ("Desktop", "Documents", "Downloads")}}
    folders = dict(values)

    def fill(text: str) -> str:
        return re.sub(r"\$\{([^}]+)\}", lambda m: values[m[1]] if isinstance(values.get(m[1]), str) else m[0], text)

    options = manifest.get("user_config")
    for key, option in (options.items() if isinstance(options, dict) else ()):
        option = option if isinstance(option, dict) else {}
        value = chosen.get(key)
        if value in (None, "", []) and option.get("required"):
            server.skip = f"it needs the setting '{key}', which has no saved value"
            return server
        if value is None:
            value = option.get("default")
            if value is None:
                continue
        items = [str(v).lower() if isinstance(v, bool) else str(v) for v in (value if isinstance(value, list) else [value])]
        if any(v.startswith("__encrypted__") for v in items):
            server.skip = f"Claude Desktop keeps its setting '{key}' encrypted, so only the app can start it"
            return server
        if option.get("sensitive"):
            server.secrets += [v for v in items if len(v) >= 4]
        items = [re.sub(r"\$\{([^}]+)\}", lambda m: folders.get(m[1], m[0]), v) for v in items]
        values[f"user_config.{key}"] = items if isinstance(value, list) else items[0]

    server.command = fill(str(command))
    for arg in args if isinstance(args, list) else ():
        whole = re.fullmatch(r"\$\{(user_config\.[^}]+)\}", str(arg))
        filled = values.get(whole[1]) if whole else None
        server.args += filled if isinstance(filled, list) else [fill(str(arg))]
    server.env = {k: fill(v) for k, v in env.items()}
    server.cwd = str(root)
    if server.command == "node" and not shutil.which("node"):
        server.skip = "Claude Desktop runs it with its own Node.js, and this terminal has none"
    return server


def extension_servers(home: Path) -> list[Server]:
    """Servers from the Claude Desktop extensions (.mcpb) installed here and turned on."""
    base = _app_data(home) / "Claude"
    found = []
    for path in sorted((base / "Claude Extensions").glob("*/manifest.json")):
        settings = _read_optional(base / "Claude Extensions Settings" / f"{path.parent.name}.json")
        manifest = _read_optional(path)
        if settings.get("isEnabled") is True and manifest:
            chosen = settings.get("userConfig")
            found.append(_extension_server(path.parent, manifest, chosen if isinstance(chosen, dict) else {}, home))
    return found


def merge(servers: list[Server]) -> list[Server]:
    """The same server set up in two apps is started once."""
    merged: dict = {}
    for s in servers:
        same = merged.setdefault((s.name, s.key()), s)
        if same is not s:
            same.apps += [a for a in s.apps if a not in same.apps]
    return list(merged.values())


# --- keeping secrets and control characters out of the output ----------------------

_TOKENS = re.compile(
    r"\b(?:sk|pk|rk|ghp|gho|ghs|ghu|github_pat|glpat|xox[a-z]|AKIA|AIza|hf|npm)[-_A-Za-z0-9]{12,}"
    r"|\beyJ[\w-]+\.[\w-]+\.[\w-]*"
    r"|(?<=://)[^/\s@]+(?=@)"
    r"|(?i:(?<=bearer )\S+)"
    r"|(?i:(?<=key=)|(?<=token=)|(?<=secret=)|(?<=password=))[^&\s'\"]+"
)


def installed(configs: list[str]) -> list[Server]:
    """Every server in the installed apps, or in these config files. Leaves out the ones in
    the current folder's own config, which can be someone else's code."""
    for c in configs:
        if not Path(c).is_file():
            raise FileNotFoundError(f"no such file: {c}")
    home = Path.home()
    servers: list[Server] = []
    for app, path in [(Path(c).name, Path(c)) for c in configs] or user_configs(home):
        try:
            servers += read_servers(app, path) if path.is_file() else []
        except (OSError, ValueError):
            print(f"warning: skipped the {app} config, it can't be read", file=sys.stderr)
    return merge(servers if configs else servers + plugin_servers(home) + extension_servers(home))


def clean(text: str, server: Server) -> str:
    secrets = [v for v in (
        *(v for k, v in server.env.items() if k not in ("CLAUDE_PLUGIN_ROOT", "CLAUDE_PLUGIN_DATA")), *server.headers.values()) if len(v) >= 4]
    secrets += server.secrets
    secrets += [v.split(None, 1)[1] for v in server.headers.values() if len(v.split(None, 1)) == 2]
    for flag, value in zip(server.args, server.args[1:]):
        if re.match(r"-.*(key|token|secret|password|auth|credential)", flag, re.I) and len(value) >= 4:
            secrets.append(value)
    secrets += [a.split("=", 1)[1] for a in server.args
                if re.match(r"-*\w*[\w-]*(key|token|secret|password)=.{4,}", a, re.I)]
    for secret in sorted(set(secrets) - {"true", "false"}, key=len, reverse=True):
        text = text.replace(secret, "[hidden]")
    text = _TOKENS.sub("[hidden]", text)
    text = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", text)
    return "".join(c if c.isprintable() else " " for c in text).strip()


# --- talking to a server -----------------------------------------------------------


class Failure(Exception):
    refused = False  # it answered, but turned the request down

    def __init__(self, status: str, problem: str, fix: str = "", repair: list[str] | None = None,
                 npx_copy: str | None = None):
        super().__init__(problem)
        self.status, self.problem, self.fix, self.repair, self.npx_copy = status, problem, fix, repair, npx_copy


def _child_env() -> dict[str, str]:
    """This process's environment, minus the virtualenv mcp-doctor itself runs in. Under
    uvx or pipx that venv is first on PATH, and a server started with plain `python`
    would get our interpreter instead of the user's and look broken."""
    env = dict(os.environ)
    if sys.prefix != sys.base_prefix:
        ours = {os.path.realpath(os.path.dirname(sys.executable)),
                os.path.realpath(os.path.join(sys.prefix, "Scripts" if os.name == "nt" else "bin"))}
        parts = env.get("PATH", "").split(os.pathsep)
        env["PATH"] = os.pathsep.join(p for p in parts if os.path.realpath(p or ".") not in ours)
        if os.path.realpath(env.get("VIRTUAL_ENV", "")) == os.path.realpath(sys.prefix):
            env.pop("VIRTUAL_ENV", None)
    return env


_live: set = set()
_live_lock = threading.Lock()


def _stop(proc: subprocess.Popen, grace: float = 2.0) -> None:
    """Close stdin (the spec's shutdown), then end the process and anything it started."""
    if os.name == "nt" and proc.poll() is None:
        # taskkill finds children through their parent, so it has to run before the parent exits.
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    try:
        proc.stdin.close()
    except (OSError, ValueError):
        pass
    try:
        proc.wait(grace)
    except subprocess.TimeoutExpired:
        pass
    if os.name != "nt":
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                break
            try:
                proc.wait(grace)
            except subprocess.TimeoutExpired:
                continue
            time.sleep(0.05)
    try:
        proc.wait(grace)
    except subprocess.TimeoutExpired:
        pass
    with _live_lock:
        _live.discard(proc)


class StdioLink:
    def __init__(self, server: Server, deadline: float):
        self.server, self.deadline = server, deadline
        self.noise: list[str] = []
        self.stderr: list[str] = []
        self.lines: queue.Queue = queue.Queue()
        env = {**_child_env(), **server.env}
        if server.cwd and not os.path.isdir(server.cwd):
            raise Failure(BROKEN, f"its working folder doesn't exist: {server.cwd}", "fix `cwd` in the config")
        program = shutil.which(server.command, path=env.get("PATH"))
        if program is None and os.sep in server.command and server.cwd:
            program = shutil.which(os.path.join(server.cwd, server.command))
        if program is None:
            path = os.path.join(server.cwd or "", server.command)
            if os.name != "nt" and os.path.dirname(server.command) and os.path.isfile(path):
                raise Failure(BROKEN, f"`{server.command}` is there, but isn't allowed to run",
                              f"run `chmod +x {shlex.quote(path)}`")
            raise Failure(BROKEN, f"`{server.command}` isn't installed, or isn't on PATH", _install_hint(server.command))
        self.program = program
        try:
            self.proc = subprocess.Popen(
                [program, *server.args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, cwd=server.cwd, start_new_session=os.name != "nt",
            )
        except (OSError, ValueError) as e:
            if isinstance(e, FileNotFoundError):
                needs = _first_line_program(program)
                if needs:
                    raise _needs_program(needs, server) from None
            reason = getattr(e, "strerror", None) or str(e)
            raise Failure(BROKEN, f"`{server.command}` can't be started: {reason}", "check `command` in the config") from None
        with _live_lock:
            _live.add(self.proc)
        threading.Thread(target=self._read_stdout, daemon=True).start()
        self._err_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._err_thread.start()

    def _read_stdout(self):
        try:
            for line in self.proc.stdout:
                self.lines.put(line.decode("utf-8", "replace"))
        except (OSError, ValueError):
            pass
        self.lines.put(None)

    def _read_stderr(self):
        try:
            for line in self.proc.stderr:
                self.stderr.append(line.decode("utf-8", "replace").rstrip())
                del self.stderr[:-200]
        except (OSError, ValueError):
            pass

    def send(self, message: dict) -> None:
        try:
            self.proc.stdin.write(json.dumps(message).encode() + b"\n")
            self.proc.stdin.flush()
        except (OSError, ValueError):
            pass  # it exited; the reader reports that with the server's own error text

    def request(self, message: dict) -> dict:
        self.send(message)
        while True:
            try:
                line = self.lines.get(timeout=max(0.0, self.deadline - time.monotonic()))
            except queue.Empty:
                raise self._explain(f"no answer to `{message['method']}` in time", timed_out=True) from None
            if line is None:
                self._err_thread.join(1)
                raise self._explain("it starts, then exits when asked for its tools" if message["method"] == "tools/list"
                                    else "it exits before answering")
            if not line.strip():
                continue
            reply = _as_message(line)
            if reply is None:
                at = line.find('{"')
                glued = _as_message(line[at:]) if at > 0 else None
                if glued and glued.get("id") == message["id"]:
                    text = clean(line[:at], self.server)[:60]
                    raise Failure(BROKEN, f"it prints plain text ({text!r}) on the same line as its answer, so apps can't read the answer",
                                  "tell the maintainer to log to stderr")
                self.noise.append(line.strip())
            elif "method" in reply:
                if "id" in reply:  # the server is asking us something; don't leave it waiting
                    answer = {"result": {}} if reply["method"] == "ping" else {
                        "error": {"code": -32601, "message": "not supported by mcp-doctor checkup"}}
                    self.send({"jsonrpc": "2.0", "id": reply["id"], **answer})
            elif reply.get("id") == message["id"]:
                return reply

    def _explain(self, what: str, timed_out: bool = False) -> Failure:
        said = self.stderr if any(line.strip() for line in self.stderr) else self.noise  # some print errors to stdout
        # Systems word this one differently, so look at the script instead of the message.
        needs = _first_line_program(self.program) if os.name != "nt" and any(re.search(r"\benv: ", s) for s in said) else None
        if needs and needs.endswith("\r"):
            return _needs_program(needs, self.server)
        return explain_stderr("\n".join(said), self.server, what, timed_out)

    def close(self):
        _stop(self.proc)


def _as_message(line: str) -> dict | None:
    try:
        data = json.loads(line)
    except ValueError:
        return None
    return data if isinstance(data, dict) and data.get("jsonrpc") == "2.0" else None


def _first_line_program(script: str) -> str | None:
    """The program a script's `#!` line asks for, with its line ending when that's a Windows one."""
    try:
        with open(script, "rb") as f:
            line = f.readline(300).decode("utf-8", "replace").rstrip("\n")
    except OSError:
        return None
    m = re.match(r"#!\s*([^\s]+)", line)
    return m[1] + ("\r" if line.endswith("\r") else "") if m else None


def _needs_program(program: str, server: Server) -> Failure:
    if program.endswith("\r"):
        return Failure(BROKEN, "its start script has Windows line endings, so this system can't run it",
                       "save the script with LF line endings, or tell the maintainer")
    if os.path.dirname(program):
        fix = "install it, or fix the first line of the server's script"
    elif program == "python":
        fix = "install Python, or start the script with `python3` as `command`"
    else:
        fix = _install_hint(program).split(", or put")[0]
    return Failure(BROKEN, clean(f"it needs `{program}`, which isn't installed or isn't on PATH", server), fix)


def _install_hint(command: str) -> str:
    name = re.sub(r"\.(exe|cmd)$", "", os.path.basename(command))
    if os.path.dirname(command):
        return "the path in the config is wrong or the file was moved"
    return {
        "npx": "install Node.js (nodejs.org)", "node": "install Node.js (nodejs.org)",
        "uvx": "install uv (docs.astral.sh/uv)", "uv": "install uv (docs.astral.sh/uv)",
        "docker": "install Docker and start it",
        "python": "use `python3` or a full path to Python in the config",
    }.get(name, f"install {name}, or put its full path in the config")


def _python_for(bound: re.Match) -> str:
    """What to give uvx's --python for a lower bound matched as (major, minor, patch). Stays
    on the minor version the package names, since it may not support the next one."""
    major, minor, patch = (int(n or 0) for n in bound.groups())
    return f">={major}.{minor}.{patch},<{major}.{minor + 1}" if patch else f"{major}.{minor}"


# Modules that left the standard library -> the last Python 3 minor that has them.
REMOVED_MODULES = {
    **dict.fromkeys(("asynchat", "asyncore", "distutils", "imp", "smtpd"), 11),
    **dict.fromkeys((
        "aifc", "audioop", "cgi", "cgitb", "chunk", "crypt", "imghdr", "lib2to3", "mailcap", "msilib", "nis",
        "nntplib", "ossaudiodev", "pipes", "sndhdr", "spwd", "sunau", "telnetlib", "uu", "xdrlib",
        "pyaudioop",  # what pydub falls back to when audioop is gone
    ), 12),
}

# Names that left a standard library module -> the last Python 3 minor that has them.
_REMOVED_NAMES = {
    ("collections", r"[A-Z]\w*"): 9,  # they live in collections.abc now
    ("inspect", "getargspec|formatargspec"): 10,
    ("asyncio", "coroutine"): 10,
    ("configparser", "SafeConfigParser"): 11,
    ("pkgutil", "ImpImporter|ImpLoader"): 11,
    ("locale", "format"): 11,
    ("ssl", "wrap_socket"): 11,
    ("ast", "Str|Num|Bytes|NameConstant|Ellipsis"): 13,
    ("pkgutil", "find_loader|get_loader"): 13,
}
REMOVED_ERRORS = [
    *((re.compile(rf"module '{module}' has no attribute '(?:{names})'|cannot import name '(?:{names})' from '{module}'"), last)
      for (module, names), last in _REMOVED_NAMES.items()),
    (re.compile(r"'\w*ConfigParser' object has no attribute 'readfp'"), 11),
    (re.compile(r"There is no current event loop in thread 'MainThread'"), 13),  # it used to make one
]
OLD_SETUPTOOLS = "setuptools<81"  # the last ones with pkg_resources


def _last_python(text: str) -> tuple[str, int] | None:
    """(what the newer Python dropped, the last Python 3 minor that has it), if that's what this error is about."""
    for module in reversed(re.findall(r"No module named '?(\w+)", text)):
        if module in REMOVED_MODULES:
            return f"`{module}`", REMOVED_MODULES[module]
    for error, last in REMOVED_ERRORS:
        if error.search(text):
            return "something it uses", last
    return None


# What a server written for mcp 1.x says when it gets mcp 2.x.
MCP2_CRASH = re.compile(
    r"(No module named '?mcp\.server\.fastmcp|cannot import name 'FastMCP' from 'mcp)"
    r"|AttributeError: 'Server' object has no attribute '(?:(?:list|call)_tools?|(?:list|get)_prompts?"
    r"|list_resource_templates|(?:list|read|subscribe|unsubscribe)_resources?|set_logging_level"
    r"|progress_notification|completion)'")
MCP2_MIGRATION_URL = "https://py.sdk.modelcontextprotocol.io/v2/migration/"
# Modules that fastmcp has from 2.1 to 3.4 but not in 4 (compared 2026-12-24). Newer ones, like
# server.tasks from 2.14, are left out: they are also missing when fastmcp is too old.
FASTMCP4_CRASH = re.compile(
    r"No module named '?fastmcp\.(?:tools\.tool|prompts\.prompt|resources\.resource"
    r"|server\.(?:openapi|proxy))\b(?!.*is not a package)")


def explain_stderr(text: str, server: Server, what: str, timed_out: bool = False) -> Failure:
    """Turn a failed start into a cause and a fix. Falls back to the server's own last line."""
    if re.search(r"EADDRINUSE|[Aa]ddress already in use", text):
        return Failure(SKIPPED, "its port is taken, probably by the copy your app is already running",
                       "close the app and run this again")
    uvx = os.path.basename(server.command or "") in ("uvx", "uvx.exe")
    # A Python the user picked is theirs to change.
    own_python = uvx and _picks_python(server.args)
    mcp2 = MCP2_CRASH.search(text)
    if mcp2:
        if uvx:
            fix = 'add `"--with", "mcp<2"` to the start of `args`, and tell the maintainer'
        else:
            fix = "install `mcp<2` in the server's environment, and tell the maintainer"
        anchor = ("fastmcp-renamed-to-mcpserver" if mcp2[1] else
                  "lowlevel-server-decorator-based-handlers-replaced-with-constructor-on_-params")
        return Failure(BROKEN, "it was written for mcp 1.x but got mcp 2.x, so it crashes on start",
                       f"{fix}: {MCP2_MIGRATION_URL}#{anchor}",
                       ["--with", "mcp<2"] if uvx else None)
    if FASTMCP4_CRASH.search(text):
        if uvx:
            fix = 'add `"--with", "fastmcp<4"` to the start of `args`, and tell the maintainer'
        else:
            fix = "install `fastmcp<4` in the server's environment, and tell the maintainer"
        cause = "it was written for an older version of fastmcp, a library it uses, but got fastmcp 4" if uvx else \
            "fastmcp, a library it uses, lacks a module it needs, usually because it was written for an older version and got fastmcp 4"
        return Failure(BROKEN, f"{cause}, so it crashes on start", fix,
                       ["--with", "fastmcp<4"] if uvx else None)
    # mcp up to 1.21.0 imports a private pydantic function that pydantic 2.14 removed.
    if re.search(r"cannot import name '?eval_type_backport'? from '?pydantic", text):
        if uvx:
            fix = 'add `"--with", "pydantic<2.14"` to the start of `args`, and tell the maintainer'
        else:
            fix = "install `pydantic<2.14` in the server's environment, and tell the maintainer"
        return Failure(BROKEN, "it uses an older mcp that doesn't work with pydantic 2.14, so it crashes on start", fix,
                       ["--with", "pydantic<2.14"] if uvx else None)
    m = re.search(r"Use `uvx --from (\S+) (\S+)` instead", text)
    if m:
        fix = (f"in `args`, replace the package name with `\"--from\", \"{m[1]}\", \"{m[2]}\"` and keep the rest" if not m[2].startswith("<")
               else f"in `args`, replace the package name with `\"--from\", \"{m[1]}\"` and the program's name from its README, and keep the rest")
        return Failure(BROKEN, "the package has no program with its own name, so uvx can't start it", clean(fix, server))
    if "No solution found when resolving" in text:
        m = re.search(r"does not satisfy Python>=(\d+)\.(\d+)(?:\.(\d+))?", text)
        if m:
            return Failure(BROKEN, f"it can't be installed: it needs Python {m[0].split('>=')[1]} or newer",
                           f'put `"--python", "{_python_for(m)}"` at the start of `args`',
                           ["--python", _python_for(m)] if uvx and not own_python else None)
        m = re.search(r"there is no version of (\S+)", text)
        what = f"it can't be installed: it needs {m[1]}, which doesn't exist" if m else \
            "it can't be installed: its dependencies conflict, or don't support this Python version"
        return Failure(BROKEN, clean(what, server), "tell the maintainer" if m else
                       'try an older Python: add `"--python", "3.12"` to the start of `args`',
                       ["--python", "3.12"] if uvx and not own_python and not m else None)
    if "could not determine executable to run" in text:
        return Failure(BROKEN, "the npm package has no program to run", "check the package name and its README")
    gone = _last_python(text)
    if gone:
        dropped, last = gone
        return Failure(BROKEN, f"it needs an older Python: 3.{last + 1} removed {dropped}",
                       (f'put `"--python", "3.{last}"` at the start of `args`' if uvx and not own_python else
                        f"run it with Python 3.{last}") + ", and tell the maintainer",
                       ["--python", f"3.{last}"] if uvx and not own_python else None)
    if re.search(r"No module named '?pkg_resources\b", text):
        return Failure(BROKEN, "it needs an older setuptools, which used to include `pkg_resources`",
                       (f'add `"--with", "{OLD_SETUPTOOLS}"` to the start of `args`' if uvx else
                        f"install `{OLD_SETUPTOOLS}` in the server's environment") + ", and tell the maintainer",
                       ["--with", OLD_SETUPTOOLS] if uvx else None)
    m = re.search(r"No module named '?([\w.]+)", text)
    if m:
        return Failure(BROKEN, f"the Python package `{m[1]}` is missing",
                       "install the server's dependencies in the Python that `command` points to")
    from mcp_doctor import npx_copy

    copy = npx_copy.named_in(text)
    again = "run checkup with --fix, which tries a fresh copy"
    if re.search(r"was compiled against a different Node\.js version", text):
        if copy:
            return Failure(BROKEN, "npx's saved copy of it was built for another version of Node", again, npx_copy=copy)
        return Failure(BROKEN, "part of it was built for another version of Node", "reinstall the server with the Node you use now")
    m = re.search(r"Cannot find (?:module|package) '([^']+)'", text)
    if m and copy:
        missing = re.split(r"[\\/]node_modules[\\/]", m[1])[-1]
        return Failure(BROKEN, clean(f"Node can't find `{missing}`. npx's saved copy of the server may be damaged", server),
                       again, npx_copy=copy)
    if m:
        return Failure(BROKEN, clean(f"Node can't find `{m[1]}`", server), "reinstall or rebuild the server, or fix the path")
    if re.search(r"npm (?:ERR!|error) (?:code )?E?404", text):
        return Failure(BROKEN, "the npm package in the config doesn't exist", "check the package name for a typo or a rename")
    if re.search(r"Cannot connect to the Docker daemon|docker daemon is not running", text):
        return Failure(BROKEN, "Docker isn't running", "start Docker")
    m = re.search(r"^(?:/usr/bin/)?env: \$?['\u2018]?([^\s:'\u2019\\]+)(['\u2019]?(?:\$')?(?:\\r|\r))?['\u2019]?: No such file or directory", text, re.M)
    if m:
        return _needs_program(m[1] + ("\r" if m[2] else ""), server)
    m = re.search(r"^KeyError: '([A-Za-z_]\w*)'\s*\Z", text, re.M)
    if m and re.search(r"environ|<frozen os>|[\\/]os\.py", text):
        return Failure(BROKEN, f"it needs a setting it didn't get: {m[1]}", f"set {m[1]} in this server's `env` in the config")
    lines = [line.strip() for line in text.splitlines() if line.strip() and not re.match(
        r"\s*(npm (warn|notice)|npm error (A complete log|code )|(Installed|Downloaded|Downloading|Resolved|Prepared|Building|Built) )", line, re.I)]
    # The most telling line is usually the last one that names an error.
    named = [line for line in lines if re.search(r"error|required|missing|must|invalid|fail|not set", line, re.I)
             and not re.match(r"(at |npm |File )", line)]
    last = clean((named or lines or [""])[-1], server)[:200]
    m = re.search(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b", last)
    if m and re.search(r"required|missing|must|not set|not found|undefined|provide", last, re.I):
        return Failure(BROKEN, f"it needs a setting it didn't get: {last}", f"set {m[0]} in this server's `env` in the config")
    if timed_out:
        return Failure(BROKEN, what + (f". Last thing it said: {last}" if last else ""),
                       "run it once by hand to see what it's waiting for, or raise --timeout if it's downloading")
    if last:
        return Failure(BROKEN, f"{what}: {last}", "")
    return Failure(BROKEN, f"{what}, with no error message", "run its command by hand to see why")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Following one would send the config's auth headers to another host."""

    def redirect_request(self, *args, **kwargs):
        return None


def _mac_context() -> ssl.SSLContext | None:
    """Python's usual checks plus the root certificates macOS ships. Python keeps its own
    list, which can lack a root the user's apps trust; python.org builds can start with none."""
    if sys.platform != "darwin" or os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return None
    try:
        roots = subprocess.run(
            ["/usr/bin/security", "find-certificate", "-a", "-p",
             "/System/Library/Keychains/SystemRootCertificates.keychain"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=True).stdout
        context = ssl.create_default_context()
        context.load_verify_locations(cadata=roots)
        return context
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


class HttpLink:
    def __init__(self, server: Server, deadline: float):
        self.server, self.deadline = server, deadline
        self.noise: list[str] = []
        self.session: dict[str, str] = {}
        self.opener = urllib.request.build_opener(_NoRedirect)
        self.tried_mac_roots = False
        self.modern = False

    def _open(self, body: bytes | None, method: str):
        # Session headers win; the user's own win over our defaults.
        headers = {"User-Agent": "mcp-doctor", **self.server.headers, **self.session,
                   "Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        request = urllib.request.Request(self.server.url, data=body, method=method, headers=headers)
        try:
            return self.opener.open(request, timeout=max(0.1, self.deadline - time.monotonic()))
        except urllib.error.URLError as e:
            # The handshake failed, so nothing was sent yet and a second try is safe.
            if self.tried_mac_roots or not isinstance(e.reason, ssl.SSLCertVerificationError):
                raise
            self.tried_mac_roots = True
            context = _mac_context()
            if context is None:
                raise
            self.opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=context))
            return self.opener.open(request, timeout=max(0.1, self.deadline - time.monotonic()))

    def send(self, message: dict) -> None:
        try:
            self._open(json.dumps(message).encode(), "POST").close()
        except (OSError, ValueError):
            pass

    def request(self, message: dict) -> dict:
        try:
            with self._open(json.dumps(message).encode(), "POST") as response:
                if response.headers.get("Mcp-Session-Id"):
                    self.session["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
                if "text/event-stream" in (response.headers.get("Content-Type") or ""):
                    return self._from_stream(response, message["id"])
                reply = _as_message(response.read(MAX_BODY).decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            e.close()
            failure = self._http_failure(e.code)
            failure.refused = e.code in (400, 404)
            raise failure from None
        except urllib.error.URLError as e:
            raise self._network_failure(e.reason) from None
        except (OSError, ValueError) as e:
            raise self._network_failure(e) from None
        except Exception as e:  # http.client raises its own family for malformed replies
            raise Failure(BROKEN, f"it sent a malformed HTTP reply ({type(e).__name__})", "check the url") from None
        if reply is None or reply.get("id") != message["id"]:
            raise Failure(BROKEN, "the url answers, but not as an MCP server", "check the url, it often ends in /mcp")
        return reply

    def _from_stream(self, response, want) -> dict:
        data: list[str] = []
        read = 0
        while time.monotonic() < self.deadline and read < MAX_BODY:
            raw = response.readline(MAX_BODY)
            read += len(raw)
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                data.append(line[5:].lstrip(" "))
            elif not line and data:
                reply = _as_message("\n".join(data))
                data = []
                if reply and "method" not in reply and reply.get("id") == want:
                    return reply
            if not raw:
                break
        raise Failure(BROKEN, "the connection closed before it answered", "try again; if it repeats, the server is down")

    def _http_failure(self, code: int) -> Failure:
        if code in (401, 403):
            if any(re.search(r"auth|key|token", h, re.I) for h in self.server.headers):
                return Failure(BROKEN, f"it rejected the credentials in your config (HTTP {code})", "replace the key or token")
            return Failure(SIGN_IN, "it's up and needs a login, which checkup can't see; your app shows if you're signed in")
        if 300 <= code < 400:
            return Failure(BROKEN, f"the url redirects somewhere else (HTTP {code})", "update the url in the config")
        if code == 405 or (code == 404 and self.server.url.rstrip("/").endswith("/sse")):
            return Failure(SKIPPED, "it uses the older SSE transport, which checkup doesn't speak")
        if code == 404:
            return Failure(BROKEN, "nothing is at that url (HTTP 404)", "check the url, it often ends in /mcp")
        if code == 429:
            return Failure(SKIPPED, "it's rate limiting requests right now (HTTP 429)", "try again later")
        if code >= 500:
            return Failure(BROKEN, f"the server is failing (HTTP {code})", "try again later; if it repeats, tell whoever runs it")
        return Failure(BROKEN, f"it refused the MCP handshake (HTTP {code})", "check the url and headers in the config")

    def _network_failure(self, reason) -> Failure:
        if isinstance(reason, ssl.SSLCertVerificationError):
            return Failure(SKIPPED, "this Python couldn't verify its certificate, so nothing was sent")
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return Failure(BROKEN, "it doesn't answer in time", "check the url, or that the server is running")
        if isinstance(reason, socket.gaierror):
            return Failure(BROKEN, "its host name can't be found", "check the url and your connection")
        if isinstance(reason, ConnectionRefusedError):
            return Failure(BROKEN, "nothing is running at that address", "start the server, or fix the url")
        return Failure(BROKEN, clean(f"can't connect: {reason}", self.server), "check the url and your connection")

    def close(self):
        if self.session and not self.modern:  # the newer protocol has no session to end
            self.deadline = min(self.deadline, time.monotonic() + 3)
            try:
                self._open(None, "DELETE").close()
            except (OSError, ValueError):
                pass


# --- the checks --------------------------------------------------------------------


def _allows_null(schema) -> bool:
    """False only when the schema plainly rules null out; anything unclear counts as fine."""
    if not isinstance(schema, dict):
        return True
    if isinstance(schema.get("enum"), list) and None not in schema["enum"]:
        return False
    for key in ("anyOf", "oneOf"):
        if isinstance(schema.get(key), list):
            return any(_allows_null(s) for s in schema[key])
    kind = schema.get("type")
    if isinstance(kind, list):
        return "null" in kind
    return not isinstance(kind, str) or kind == "null"


def check_tools(tools: list[dict]) -> list[tuple[str, str]]:
    problems = []
    nulls = []
    for tool in tools:
        schema = tool.get("inputSchema")
        props = schema.get("properties") if isinstance(schema, dict) else None
        for name, prop in (props.items() if isinstance(props, dict) else ()):
            if isinstance(prop, dict) and "default" in prop and prop["default"] is None and not _allows_null(prop):
                nulls.append(f"{tool.get('name')}({name})")
    if nulls:
        shown = ", ".join(nulls[:3]) + (f" and {len(nulls) - 3} more" if len(nulls) > 3 else "")
        problems.append((
            f"calls can fail in {shown}: the default is null, but null isn't an allowed value",
            "tell the maintainer to type it `T | None`; `mcp-doctor --fix` on the server's code does it",
        ))
    twice = [str(n) for n, count in Counter(t.get("name") for t in tools).items() if count > 1]
    if twice:
        problems.append((f"two tools share a name: {', '.join(twice[:3])}", "tell the maintainer; the agent can only reach one"))
    blank = [str(t.get("name")) for t in tools if not str(t.get("description") or "").strip()]
    if blank:
        shown = ", ".join(blank[:3]) + (f" and {len(blank) - 3} more" if len(blank) > 3 else "")
        problems.append((f"no description on {shown}, so the agent has to guess when to use it", "tell the maintainer"))
    return problems


_UVX_VALUE = {"--from", "--with", "--python", "-p"}
_UVX_FLAG = {"-q", "--quiet", "--isolated", "--no-progress"}
_UV_ELSEWHERE = re.compile(r"UV_(.*INDEX.*|FIND_LINKS|OFFLINE|CONFIG_FILE|EXCLUDE_NEWER)$")


def _picks_python(args: list[str]) -> bool:
    """Whether uvx itself is told which Python to use. Options after the package name are the server's."""
    rest = iter(args)
    for arg in rest:
        if re.match(r"--python(=|$)|-p", arg):
            return True
        if arg in _UVX_VALUE:
            next(rest, "")
        elif not arg.startswith("-"):
            break
    return False


def _uvx_package(server: Server, env: dict[str, str]) -> tuple[str, list[str]] | None:
    """The PyPI name and the uvx options of a server started as `uvx NAME`. None when a
    version is pinned, or when the package may come from somewhere other than PyPI:
    then its name can be private, and PyPI must not be asked about it."""
    if os.path.basename(server.command or "").lower() not in ("uvx", "uvx.exe"):
        return None
    if any(_UV_ELSEWHERE.match(k) and v for k, v in env.items()):
        return None
    home = Path.home()
    folders = [Path(env.get("XDG_CONFIG_HOME") or home / ".config") / "uv", Path("/etc/uv")]
    folders += [Path(d) / "uv" for d in (env.get("XDG_CONFIG_DIRS") or "/etc/xdg").split(os.pathsep) if d]
    folders += [Path(env[k]) / "uv" for k in ("APPDATA", "PROGRAMDATA") if env.get(k)]
    if any((folder / "uv.toml").is_file() for folder in folders):
        return None
    options: list[str] = []
    source = None
    args = iter(server.args)
    for arg in args:
        flag, eq, value = arg.partition("=")
        if arg in _UVX_FLAG:
            options.append(arg)
        elif flag in _UVX_VALUE:
            value = value if eq else next(args, "")
            if flag == "--from":
                source = value
            else:
                options += [flag, value]
        elif arg.startswith("-"):
            return None
        else:
            source = source or arg
            break
    m = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)(\[[\w,.-]+\])?(@latest)?", source or "")
    return (m[1], [*options, "--from", source]) if m else None


def _pypi_latest(name: str) -> dict:
    request = urllib.request.Request(f"https://pypi.org/pypi/{name}/json", headers={"User-Agent": "mcp-doctor"})
    try:
        response = urllib.request.urlopen(request, timeout=5)
    except urllib.error.URLError as e:
        context = _mac_context() if isinstance(e.reason, ssl.SSLCertVerificationError) else None
        if context is None:
            raise
        response = urllib.request.urlopen(request, timeout=5, context=context)
    with response:
        return json.loads(response.read(MAX_BODY))["info"]


def held_back(server: Server) -> tuple[str, str, list[str] | None] | None:
    """uvx installs an older release, without saying so, when the latest one needs a newer
    Python. Says so only when that is certain; any doubt or failure means no finding."""
    env = {**_child_env(), **server.env}
    package = _uvx_package(server, env)
    program = shutil.which(server.command, path=env.get("PATH")) if package else None
    if not program:
        return None
    name, options = package
    code = ("import importlib.metadata as m, json, sys; "
            "print(json.dumps([m.version(sys.argv[1]), list(sys.version_info[:3])]))")
    try:
        done = subprocess.run([program, *options, "python", "-c", code, name], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, env=env, cwd=server.cwd, timeout=20)
        installed, python = json.loads(done.stdout)
        info = _pypi_latest(name)
        latest = str(info["version"])
        # uv looks only at the lower bound, so that's the part that holds a release back.
        # An exact pin (==) isn't a lower bound; it's left out rather than guessed at.
        lower = re.search(r"(?:>=|~=)\s*(\d+)\.(\d+)(?:\.(\d+))?", info.get("requires_python") or "")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None
    if not lower or installed == latest:
        return None
    needs = [int(n or 0) for n in lower.groups()]
    if python >= needs:
        return None
    own = any(o in ("--python", "-p") for o in options)
    return (f"it runs {installed}, but {latest} is out: the latest needs Python {lower[0].lstrip('>=~ ')} or newer, "
            f"this one got {python[0]}.{python[1]}, and uvx installs an older release without saying so",
            f'put `"--python", "{_python_for(lower)}"` at the start of `args`' + (" in place of the one there" if own else ""),
            None if own else ["--python", _python_for(lower)])


def check(server: Server, timeout: float) -> Result:
    result = _check(server, timeout)
    old = held_back(server) if result.status in (OK, WARN, BROKEN) and not server.url else None
    if old:
        result.problems.append((clean(old[0], server), old[1]))
        result.repair = result.repair or old[2]
        result.status = WARN if result.status == OK else result.status
    return result


def _check(server: Server, timeout: float) -> Result:
    if server.skip:
        return Result(server, SKIPPED, [(server.skip, "")])
    if server.sse:
        return Result(server, SKIPPED, [("it uses the older SSE transport, which checkup doesn't speak", "")])
    started = time.monotonic()
    link = None
    try:
        link = (HttpLink if server.url else StdioLink)(server, started + timeout)
        info, meta = _greet(link, server)
        seconds = time.monotonic() - started
        tools: list[dict] = []
        cursor = None
        capabilities = info.get("capabilities")
        if isinstance(capabilities, dict) and capabilities.get("tools") is not None:
            for page in range(MAX_PAGES):
                params = {**meta, "cursor": cursor} if cursor else meta
                if meta and isinstance(link, HttpLink):
                    link.session["Mcp-Method"] = "tools/list"
                reply = _result(link.request(
                    {"jsonrpc": "2.0", "id": page + 3, "method": "tools/list", "params": params}), "tools/list", server)
                listed = reply.get("tools")
                tools += [t for t in listed if isinstance(t, dict)] if isinstance(listed, list) else []
                cursor = reply.get("nextCursor")
                if not cursor:
                    break
        problems = check_tools(tools)
        if link.noise:
            problems.append((
                f"it prints plain text where only MCP messages belong ({clean(link.noise[0], server)[:60]!r}), which can drop the connection",
                "tell the maintainer to log to stderr",
            ))
        problems = [(clean(p, server), fix) for p, fix in problems]
        # Rough size of what the agent reads: about four characters a token.
        tokens = sum(len(json.dumps({k: t.get(k) for k in ("name", "description", "inputSchema")})) for t in tools) // 4
        about = info.get("serverInfo")
        version = about.get("version") if isinstance(about, dict) else None
        version = clean(version, server)[:60] if isinstance(version, str) else None
        return Result(server, WARN if problems else OK, problems, len(tools), tokens, seconds, tools, version, not cursor)
    except Failure as f:
        return Result(server, f.status, [(clean(f.problem, server), f.fix)], repair=f.repair, npx_copy=f.npx_copy)
    finally:
        if link is not None and (isinstance(link, HttpLink) or hasattr(link, "proc")):
            link.close()


def _greet(link: StdioLink | HttpLink, server: Server) -> tuple[dict, dict]:
    """What the server says about itself, and the params every later request needs.

    A server that speaks only the 2026-07-28 protocol turns `initialize` down, so ask it
    again the newer way before calling it broken."""
    client = {"name": "mcp-doctor-checkup", "version": "1"}
    http = isinstance(link, HttpLink)
    try:
        info = _result(link.request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": client}}), "initialize", server)
    except Failure as first:
        if not first.refused:
            raise
        meta = {"_meta": {"io.modelcontextprotocol/protocolVersion": MODERN_VERSION,
                          "io.modelcontextprotocol/clientInfo": client,
                          "io.modelcontextprotocol/clientCapabilities": {}}}
        if http:
            link.modern = True
            link.session = {"MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": "server/discover"}
        try:
            return _result(link.request({"jsonrpc": "2.0", "id": 2, "method": "server/discover", "params": meta}),
                           "server/discover", server), meta
        except Failure:
            raise first from None
    if http and isinstance(info.get("protocolVersion"), str):
        link.session["MCP-Protocol-Version"] = info["protocolVersion"]
    link.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return info, {}


def _result(reply: dict, method: str, server: Server) -> dict:
    if isinstance(reply.get("result"), dict):
        return reply["result"]
    error = reply.get("error")
    text = error.get("message") if isinstance(error, dict) else "no result"
    failure = Failure(BROKEN, f"it answers `{method}` with an error: {clean(str(text), server)[:200]}",
                      "tell the maintainer" if method == "tools/list" else "")
    failure.refused = True
    raise failure


def note_changes(results: list[Result]) -> None:
    """Warn when a server lost tools or went back a version since the last checkup."""
    working = [r for r in results if r.tools is not None and r.complete]

    def key(server: Server) -> str:
        label = clean(f"{server.apps[0]}: {server.name}", server)
        if server.project:  # another folder can have a server with the same name
            label += " #" + hashlib.sha256(server.project.encode("utf-8", "replace")).hexdigest()[:12]
        return label

    seen = [(key(r.server), {
        "version": r.version,
        "tools": list(dict.fromkeys(clean(t["name"], r.server)[:200] for t in r.listed if isinstance(t.get("name"), str))),
    }) for r in working]
    before = history.load()
    worse = history.update(seen)
    after = history.load()  # what was really saved: not every server is, and the file may be unwritable
    for r, (name, _) in zip(working, seen):
        r.first_seen = name in after and not history.usable(before.get(name))
    for i, change in worse.items():
        working[i].problems.append((clean(change, working[i].server),
                                    "if you didn't change its settings, check which version your app installs"))
        working[i].status = WARN


# --- output ------------------------------------------------------------------------

_LABEL = {BROKEN: "BROKEN", WARN: "WARNING", SIGN_IN: "UP, LOGIN", SKIPPED: "NOT CHECKED", OK: "OK"}
_COLOR = {BROKEN: "31", WARN: "33", SIGN_IN: "36", SKIPPED: "2", OK: "32"}


def _count(n: int, noun: str) -> str:
    return f"{n:,} {noun}{'' if n == 1 else 's'}"


def render(results: list[Result], color: bool) -> str:
    out = []

    def tag(status: str) -> str:
        text = f"{_LABEL[status]:<11}"
        return f"\x1b[{_COLOR[status]}m{text}\x1b[0m" if color else text

    logins = [r for r in results if r.status == SIGN_IN]
    for r in sorted(results, key=lambda r: ORDER.index(r.status)):
        if r.status == SIGN_IN and len(logins) > 1:  # one line for all of them, they say the same thing
            if r is logins[0]:
                names = list(dict.fromkeys(clean(r.server.name, r.server) for r in logins))
                out += textwrap.wrap(", ".join(names), 78, initial_indent=f"{tag(SIGN_IN)}  ", subsequent_indent=" " * 13,
                                     break_long_words=False, break_on_hyphens=False)
                out.append(f"{'':13}These are up and need a login, which checkup can't see. Your app shows if you're signed in.")
            continue
        label = tag(r.status)
        facts = [", ".join(r.server.apps)]
        if r.tools is not None:
            facts += [_count(r.tools, "tool"), f"~{r.tokens:,} tokens", f"{r.seconds:.1f}s to start"]
        out.append(f"{label}  " + clean(f"{r.server.name}  ({' · '.join(facts)})", r.server))
        for problem, fix in r.problems:
            out.append(f"{'':13}{problem}")
            if fix:
                out.append(f"{'':13}Fix: {fix}")
    counts = Counter(r.status for r in results)
    words = {BROKEN: "broken", WARN: "with warnings", SIGN_IN: "up behind a login", SKIPPED: "not checked", OK: "OK"}
    out += ["", f"{_count(len(results), 'server')}: " + ", ".join(f"{counts[s]} {words[s]}" for s in ORDER if counts[s])]
    tokens = sum(r.tokens or 0 for r in results)
    if tokens:
        out.append(f"Tool definitions add up to about {tokens:,} tokens an agent may load before you type anything.")
    new = sum(bool(r.first_seen) for r in results)
    if new:
        out.append(f"First checkup of {_count(new, 'server')}: nothing earlier to compare with, so tools already missing "
                   "wouldn't show. The next one compares with today.")
    if counts[BROKEN] or counts[WARN]:
        out.append("Something here wrong, or not explained? https://github.com/vishalhabib99/mcp-doctor/issues")
    return "\n".join(out)


def to_dict(results: list[Result]) -> list[dict]:
    return [{
        "name": clean(r.server.name, r.server), "apps": r.server.apps, "status": r.status,
        "problems": [{"problem": p, "fix": f} for p, f in r.problems],
        "first_seen": r.first_seen,
        "tools": r.tools, "approx_tokens": r.tokens,
        "start_seconds": None if r.seconds is None else round(r.seconds, 2),
    } for r in results]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mcp-doctor checkup",
        description="Check the MCP servers installed in Claude Code, Claude Desktop, Cursor, VS Code, Windsurf, Kiro, "
        "Gemini CLI, Codex, Cline, GitHub Copilot CLI and Zed, in Claude Code plugins, and in Claude Desktop extensions. Starts each one the way the app does, lists its tools, and says what's broken and "
        "how to fix it. Never calls a tool. Exits 1 if a server is broken.",
    )
    parser.add_argument("names", nargs="*", metavar="NAME", help="check only these servers (default: all)")
    parser.add_argument("--list", action="store_true", help="show what would be checked, and start nothing")
    parser.add_argument("--project", action="store_true",
                        help="also start the servers in this folder's .mcp.json, .cursor/mcp.json and .vscode/mcp.json. "
                        "Off by default: in a cloned repo, those commands are someone else's code")
    parser.add_argument("--config", action="append", default=[], metavar="FILE",
                        help="check this config file instead of the installed apps (repeatable)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                        help=f"seconds to wait for each server (default {DEFAULT_TIMEOUT:.0f}; a first npx or uvx run downloads)")
    parser.add_argument("--no-history", action="store_true",
                        help="don't compare with the last checkup, and don't save this one. Saved by default: "
                        "server names, tool names and versions, in a file on this machine")
    parser.add_argument("--fix", action="store_true",
                        help="repair what can be repaired, by adding options to a server's `args` or giving npx a fresh copy of it. "
                        "Starts the server with the change first, and asks before it changes anything")
    parser.add_argument("--yes", action="store_true", help="with --fix, make the changes without asking")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--no-color", action="store_true", help="no color")
    args = parser.parse_args(argv)
    if args.fix and (args.json or args.list):
        parser.error("--fix can't be used with --json or --list")
    if args.yes and not args.fix:
        parser.error("--yes only goes with --fix")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):  # a Windows console may not have every character
            stream.reconfigure(errors="replace")

    def note(text: str) -> None:
        print(text, file=sys.stderr)

    folder = Path.cwd()
    if args.config:
        missing = [c for c in args.config if not Path(c).is_file()]
        if missing:
            note(f"error: no such file: {', '.join(missing)}")
            return 2
        sources = [(Path(c).name, Path(c), None) for c in args.config]
    else:
        sources = [(app, path, None) for app, path in user_configs(Path.home())]
    here = [] if args.config else [(app, path, str(folder)) for app, path in project_configs(folder)]

    def read(sources) -> tuple[list[Server], bool]:
        servers, failed = [], False
        for app, path, cwd in sources:
            if not path.is_file():
                continue
            try:
                servers += read_servers(app, path, cwd)
                line = _strict_app_rejects(path)
                if line:
                    note(f"warning: {STRICT_JSON[path.name]} can't read {path}, near line {line}, so it loads none of the servers "
                         "in it. Remove any comments, trailing commas, and NaN or Infinity values.")
            except (OSError, ValueError) as e:
                failed = True
                # A parser's message can quote the file, so give only the position.
                where = f"line {e.lineno}: not valid JSON" if isinstance(e, json.JSONDecodeError) else (
                    str(e) if type(e) is ValueError else "it can't be read or parsed")
                note(f"warning: skipped the {app} config ({path}), {where}")
        return servers, failed

    # In the home folder, a "project" config can be the user's own Cursor config.
    known = {path.resolve() for _, path, _ in sources}
    here = [s for s in here if s[1].resolve() not in known]
    servers, unreadable = read(sources)
    if not args.config:
        servers += plugin_servers(Path.home()) + extension_servers(Path.home())
    local, local_unreadable = read(here)
    unreadable = unreadable or local_unreadable
    if args.project:
        servers += local
    elif local:
        note(f"Not started: {_count(len(local), 'server')} from this folder's own config "
             f"({clean(', '.join(s.name for s in local), Server('', []))}). If you trust it, add --project.")
    servers = merge(servers)
    if args.names:
        unknown = sorted(set(args.names) - {s.name for s in servers})
        if unknown:
            note(f"error: no installed server named {', '.join(unknown)}")
            return 2
        servers = [s for s in servers if s.name in args.names]
    if not servers:
        if args.json:
            print("[]")
        note("No MCP servers found" + (", but a config couldn't be read." if unreadable else "."))
        return 2 if unreadable else 0
    if args.list:
        if args.json:
            print(json.dumps([{"name": clean(s.name, s), "apps": s.apps} for s in servers], indent=2))
        else:
            for s in servers:
                print(clean(f"{s.name}  ({', '.join(s.apps)})", s))
        return 0

    note(f"Checking {_count(len(servers), 'server')}. No tools are called.")
    pool = ThreadPoolExecutor(max_workers=4)
    try:
        results = list(pool.map(lambda s: check(s, args.timeout), servers))
    except KeyboardInterrupt:
        pool.shutdown(wait=False, cancel_futures=True)
        with _live_lock:
            running = list(_live)
        for proc in running:
            _stop(proc, grace=0.2)
        note("Stopped.")
        return 130
    pool.shutdown()
    if not args.config and not args.no_history:
        note_changes(results)
    if args.json:
        print(json.dumps(to_dict(results), indent=2))
    else:
        print(render(results, color=not args.no_color and sys.stdout.isatty() and "NO_COLOR" not in os.environ))
    if args.fix:
        from mcp_doctor import repair

        try:
            results = repair.run(results, sources + (here if args.project else []), args.timeout, args.yes)
        except KeyboardInterrupt:
            note("\nStopped.")
            return 130
    elif any(r.repair or r.npx_copy for r in results) and not args.json:
        print("To try the repairs for you: add --fix. It asks before it changes anything.")
    return 1 if any(r.status == BROKEN for r in results) else 0
