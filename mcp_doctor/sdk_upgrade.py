"""Python SDK v2 readiness: a server that crashes on a fresh install.

`mcp` 2.0.0 (2026-07-28) removed `mcp.server.fastmcp` (FastMCP is now
`MCPServer` in `mcp.server.mcpserver`), a handful of other v1 imports, and the
low-level `Server`'s handler decorators (`@server.list_tools()`). A server
that still uses them and declares `mcp` without an upper bound
(`mcp>=1.6`, `mcp[cli]`) gets mcp 2.x from pip/uvx today and fails to start
with `ModuleNotFoundError: No module named 'mcp.server.fastmcp'`. The eight
newest reports of this (2026-10-13..18) were all from users who installed a
server and couldn't start it.

The removed names below were taken by diffing the public modules of mcp
1.30.0 and 2.3.0, keeping only what a server or client actually imports.
Imports inside `try: ... except ImportError:` are a deliberate v1/v2 shim
and aren't flagged. The dependency is read from the nearest pyproject.toml,
setup.py or requirements.txt that declares `mcp` (the files the in-browser
check also downloads); a server that declares none isn't flagged, since
which `mcp` it gets can't be known. Nor is one whose manifest also asks for
a package that itself requires mcp<2 (`_CAPPING_PACKAGES`): the resolver
keeps mcp on 1.x for it. When only the newest release it allows caps mcp
(older allowed ones don't) and it's listed above `mcp`, pip and uv install
mcp 1.x today but a resolver may still backtrack to the uncapped release, so
that's a warning, not an error. Listed below `mcp`, uv takes mcp 2.x: an error.
A pyproject that pins mcp to 1.x in one place and 2.x in another isn't flagged
either: it tests both majors, so its v1 imports are deliberate.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from .analyzer import RepoIssue
from . import pypi_caps

# Modules that no longer exist in mcp 2.x (any submodule too).
_REMOVED_MODULES = (
    "mcp.server.fastmcp",
    "mcp.server.websocket",
    "mcp.client.websocket",
    "mcp.shared.session",
    "mcp.shared.version",
    "mcp.shared.progress",
    "mcp.shared.response_router",
    "mcp.server.experimental",
    "mcp.shared.experimental",
    "mcp.server.lowlevel.experimental",
    "mcp.server.lowlevel.func_inspection",
)
# Names a v1 module exported that its v2 version doesn't, checked against the
# released 2.0.0, 2.1.0 and 2.3.0. JSONRPCMessage and the Client*/Server* message
# unions are still exported by `mcp` and `mcp.types` in all of them, so they are
# not here (databrickslabs/mcp's base.py was a false positive).
_REMOVED_NAMES = {
    "mcp": {"McpError"},
    "mcp.types": {"Content", "Cursor", "ResourceReference"},
    "mcp.server": {"FastMCP", "fastmcp"},
    "mcp.shared.exceptions": {"McpError"},
    "mcp.client.streamable_http": {"streamablehttp_client"},
    "mcp.shared.memory": {"create_connected_server_and_client_session"},
}
# The low-level Server's handler decorators, all gone in 2.x (handlers are now
# constructor arguments, `Server(on_list_tools=...)`). `@server.list_tools()`
# runs when the module loads, so it fails at start with an AttributeError
# (BeehiveInnovations/pal-mcp-server's server.py).
_LOWLEVEL_SERVER_MODULES = ("mcp.server", "mcp.server.lowlevel", "mcp.server.lowlevel.server")
_LOWLEVEL_DECORATORS = {
    "list_tools", "call_tool", "list_resources", "read_resource", "list_prompts", "get_prompt",
    "list_resource_templates", "completion", "set_logging_level", "subscribe_resource",
    "unsubscribe_resource", "progress_notification",
}
_MIGRATION_URL = "https://py.sdk.modelcontextprotocol.io/v2/migration/"

_MANIFESTS = ("pyproject.toml", "setup.py", "requirements.txt")
# A requirement on the SDK itself: `mcp`, `mcp[cli]`, not `mcp-server-git` or `fastmcp`.
_QUOTED_REQ = re.compile(r"""["']mcp(?:\[[^\]]*\])?\s*([<>=!~^][^"';]*)?(?:;[^"']*)?["']""")
_POETRY_REQ = re.compile(r"""^\s*["']?mcp["']?\s*=\s*(?:["']([^"']*)["']|\{[^}]*?version\s*=\s*["']([^"']*)["'])""", re.M)
# One line only: [^;#] alone also matched newlines, so the mcp specifier swallowed
# every later requirement (and a later package's "<2" read as capping mcp).
_REQ_LINE = re.compile(r"^[ \t]*mcp(?:\[[^\]]*\])?[ \t]*([<>=!~^][^;#\r\n]*)?(?:[;#][^\r\n]*)?\r?$", re.M)
# Any specifier that keeps mcp below 2: <2, <2.0, <1.9, <=1.x, ==1.x, ~=1.x, poetry ^1 / ~1.
_CAPPED = re.compile(r"<\s*=?\s*[01](?:\.|\s*$|\s*,)|<\s*2(?:\.0)*(?![.\d])|={2,3}\s*[01]\.|~=\s*[01]\.|\^\s*[01]\b|(?<![=<>!])~\s*[01]\b")
# A lower bound that already rules out 1.x (e.g. "mcp>=2.0.0,<3.0.0"): capped, but every install is 2.x.
_V2_ONLY = re.compile(r">=\s*[2-9]|={2,3}\s*[2-9]|~=\s*[2-9]")

# Packages known to keep mcp below 2, as release ranges read from PyPI on
# 2026-11-02 (`pypi_caps` looks up any other package when online). A manifest's
# requirement counts only if EVERY release it allows is in the capping range:
# resolvers differ, and uv backtracks the other package to an older release
# when `mcp` is listed first, so "the newest release caps" isn't enough
# (bug #146: `mcp` then `semantic-kernel` resolves mcp 2.3.0 with 1.44.0).
#   name: (first capping release, first release after the range, newest release,
#          extras the cap needs or None)
#  - google-adk: 1.11.0+ require mcp<2; 2.0-2.9 only through [mcp]/[all]/[test];
#    2.10+ allow mcp<3 (google/adk-recipes: `google-adk>=1.31.0,<2.0.0`).
#  - langchain-mcp-adapters: only 0.3.2 (the newest) requires mcp<2.
#  - agno: 2.8.6 to 3.0.5 require mcp<2, only through [mcp]; 3.0.6+ need mcp>=2.1
#    (IBM/ibmi-mcp-server's client: `agno[mcp]==2.9.0`).
#  - chainlit: 2.4.0+ (newest 2.12.0) require mcp<2; older ones don't depend on mcp.
#  - semantic-kernel: 1.44.1+ (newest 1.46.0) require mcp<2.
#  - mcp-proxy-for-aws: 1.2.0+ (newest 1.7.0) pin fastmcp 3.2-3.4, whose
#    fastmcp-slim requires mcp<2; earlier fastmcp ranges let mcp 2.x in.
# Not here: strands-agents (mcp<2.2 allows 2.1.x), openai-agents (<3).
_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[([^\]]*)\])?\s*([^;#]*)")
_CAPPING_PACKAGES = {
    "google-adk": [((1, 11, 0), (2, 0, 0), (2, 13, 0), None), ((1, 11, 0), (2, 10, 0), (2, 13, 0), {"mcp", "all", "test"})],
    "langchain-mcp-adapters": [((0, 3, 2), (99,), (0, 3, 2), None)],
    "agno": [((2, 8, 6), (3, 0, 6), (3, 1, 12), {"mcp"})],
    "chainlit": [((2, 4, 0), (99,), (2, 12, 0), None)],
    "semantic-kernel": [((1, 44, 1), (99,), (1, 46, 0), None)],
    "mcp-proxy-for-aws": [((1, 2, 0), (99,), (1, 7, 0), None)],
}


def _ver(text: str) -> tuple[int, ...]:
    return _pad(tuple(int(p) for p in re.findall(r"\d+", text)[:3]))


def _pad(v: tuple[int, ...]) -> tuple[int, ...]:
    """Three parts, so (1, 2) compares equal to (1, 2, 0), not below it."""
    return (tuple(v) + (0, 0, 0))[:3]


def _range_of(spec: str, latest: tuple[int, ...]) -> tuple[tuple[int, ...], tuple[int, ...], bool]:
    """The (lowest, highest, highest-is-inclusive) releases `spec` can allow."""
    lo, hi, incl = (0, 0, 0), _pad(latest), True
    for op, v in re.findall(r"(===?|~=|<=|>=|!=|<|>|\^|~)\s*([\d][\w.*]*)", spec):
        n = _ver(v)
        if op in ("==", "==="):
            return n, n, True
        if op in (">=", ">", "~=", "^", "~"):
            lo = max(lo, n)
        if op in ("~=", "^", "~"):
            parts = [int(x) for x in re.findall(r"\d+", v)[:3]]  # as written: ~=2.9 is <3, ~=2.9.1 is <2.10
            parts = parts[:-1] if op == "~=" and len(parts) > 1 else parts[:1] if (op == "^" or len(parts) == 1) else parts[:2]
            parts[-1] += 1
            if _pad(tuple(parts)) <= hi:
                hi, incl = _pad(tuple(parts)), False
        elif op in ("<", "<="):
            if n < hi or (n == hi and op == "<"):
                hi, incl = n, op == "<="
    return lo, hi, incl


def _always_caps(spec: str, extras: set[str], ranges) -> bool:
    for low, high, latest, needs in ranges:
        if needs and not (needs & extras):
            continue
        low, high = _pad(low), _pad(high)
        lo, hi, incl = _range_of(spec, latest)
        if lo >= low and (hi < high if incl else hi <= high):
            return True
    return False


def _newest_caps(spec: str, extras: set[str], ranges) -> bool:
    """The newest release `spec` allows (what pip and uv pick first) is in a capping range."""
    for low, high, latest, needs in ranges:
        if needs and not (needs & extras):
            continue
        _, hi, incl = _range_of(spec, latest)
        if incl and _pad(low) <= hi < _pad(high):
            return True
    return False


def _is_removed_module(name: str) -> bool:
    return any(name == m or name.startswith(m + ".") for m in _REMOVED_MODULES)


def _removed_import(node: ast.AST) -> str | None:
    """The removed v1 import a node makes, as it's written, or None."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            if _is_removed_module(alias.name):
                return f"import {alias.name}"
        return None
    if isinstance(node, ast.ImportFrom) and node.module and not node.level:
        mod = node.module
        if _is_removed_module(mod):
            return f"from {mod} import ..."
        gone = sorted(_REMOVED_NAMES.get(mod, set()) & {a.name for a in node.names})
        if gone:
            return f"from {mod} import {', '.join(gone)}"
    return None


def _catches_import_error(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(isinstance(t, ast.Name) and t.id in ("ImportError", "ModuleNotFoundError", "Exception") for t in types)


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _lowlevel_decorators(tree: ast.Module) -> list[tuple[int, str]]:
    """`@server.list_tools()`-style handlers on a low-level `Server(...)` instance."""
    server_names = {
        a.asname or a.name for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom) and n.module in _LOWLEVEL_SERVER_MODULES and not n.level
        for a in n.names if a.name == "Server"
    }
    if not server_names:
        return []
    instances: set[str] = set()
    for n in ast.walk(tree):
        value = n.value if isinstance(n, (ast.Assign, ast.AnnAssign)) else None
        if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in server_names:
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            instances.update(d for d in map(_dotted, targets) if d)
    # A file that checks for or installs the decorators itself has a v2 shim
    # (maven-decoder-mcp: `if not hasattr(self.server, "list_tools"): self.server.list_tools = ...`).
    for n in ast.walk(tree):
        if (
            isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "hasattr"
            and len(n.args) == 2 and isinstance(n.args[1], ast.Constant) and n.args[1].value in _LOWLEVEL_DECORATORS
        ) or (
            isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store) and n.attr in _LOWLEVEL_DECORATORS
        ):
            return []
    hits = []
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in n.decorator_list:
                func = dec.func if isinstance(dec, ast.Call) else None
                if isinstance(func, ast.Attribute) and func.attr in _LOWLEVEL_DECORATORS and _dotted(func.value) in instances:
                    hits.append((dec.lineno, f"@{_dotted(func)}()"))
    return hits


# Names that only a v2-aware branch would use; seeing one next to a v1 import
# means the code picks per version.
_V2_NAMES = {"streamable_http_client", "MCPServer", "mcpserver", "MCPError"}


def _mentions_v2(nodes: list[ast.stmt]) -> bool:
    for stmt in nodes:
        for n in ast.walk(stmt):
            if isinstance(n, ast.ImportFrom) and (
                (n.module or "").endswith(".mcpserver") or any(a.name in _V2_NAMES for a in n.names)
            ):
                return True
            if isinstance(n, ast.Name) and n.id in _V2_NAMES:
                return True
    return False


def _version_branch_guarded(tree: ast.Module) -> set[int]:
    """v1 imports behind an `if` that dispatches to the v2 API.

    strands-agents/harness-sdk: `if MCP_V2: from ... import streamable_http_client; ...; return ...`
    followed by `from mcp.client.streamable_http import streamablehttp_client`. Only an `if` whose
    branch uses a v2 name counts, so an unrelated early return doesn't hide a real crash.
    """
    guarded: set[int] = set()
    for owner in ast.walk(tree):
        for body in (getattr(owner, f, None) for f in ("body", "orelse", "finalbody")):
            if not isinstance(body, list):
                continue
            for i, stmt in enumerate(body):
                if not isinstance(stmt, ast.If):
                    continue
                if _mentions_v2(stmt.body):
                    guarded.update(id(n) for b in stmt.orelse for n in ast.walk(b))
                    if stmt.body and isinstance(stmt.body[-1], (ast.Return, ast.Raise)):
                        guarded.update(id(n) for b in body[i + 1:] for n in ast.walk(b))
                if _mentions_v2(stmt.orelse):
                    guarded.update(id(n) for b in stmt.body for n in ast.walk(b))
    return guarded


def _first_removed_import(tree: ast.Module) -> tuple[int, str] | None:
    guarded: set[int] = set()
    for node in ast.walk(tree):
        # Either branch of the shim may hold the v1 import.
        # A handler that only raises isn't a fallback: the server still fails to
        # start, with the handler's message (ShadowLoveElysia/AiNiee-Next raises
        # "Missing Python module" when mcp 2.x is installed).
        if isinstance(node, ast.Try) and any(
            _catches_import_error(h) and not isinstance(h.body[-1], ast.Raise) for h in node.handlers
        ):
            guarded.update(id(n) for n in ast.walk(node))
    guarded |= _version_branch_guarded(tree)
    hits = [
        (node.lineno, what) for node in ast.walk(tree)
        if id(node) not in guarded and (what := _removed_import(node))
    ] + _lowlevel_decorators(tree)
    return min(hits) if hits else None


def _pyproject_requirements(text: str, base_only: bool = False) -> list[str] | None:
    """Requirement strings from a pyproject's dependency tables, or None without a TOML parser.

    `base_only`: just `[project].dependencies`, what every install gets. A cap in an
    optional extra or dependency group isn't guaranteed to be installed next to the
    server that needs it (temporalio/samples-python: the cap is in `google-genai`,
    the server that breaks installs `google-adk`)."""
    try:
        import tomllib  # Python 3.11+
    except ImportError:
        try:
            import tomli as tomllib  # type: ignore[no-redef]
        except ImportError:
            return None
    try:
        data = tomllib.loads(text)
    except Exception:
        return []
    reqs: list[str] = []
    project = data.get("project") or {}
    reqs += project.get("dependencies") or []
    if base_only:
        return [r for r in reqs if isinstance(r, str)]
    for group in (project.get("optional-dependencies") or {}).values():
        reqs += group or []
    for group in (data.get("dependency-groups") or {}).values():
        reqs += [r for r in group or [] if isinstance(r, str)]
    poetry = (data.get("tool") or {}).get("poetry") or {}
    tables = [poetry.get("dependencies") or {}] + [
        g.get("dependencies") or {} for g in (poetry.get("group") or {}).values() if isinstance(g, dict)
    ]
    for table in tables:
        spec = table.get("mcp")
        if isinstance(spec, dict):
            spec = spec.get("version", "")
        if isinstance(spec, str):
            reqs.append("mcp" + ("" if spec.strip() == "*" else spec))
    return [r for r in reqs if isinstance(r, str)]


def _mcp_requirement(manifest: Path) -> str | None:
    """The version specifier `manifest` gives `mcp` ("" for none), or None if it doesn't declare mcp."""
    try:
        text = manifest.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    if manifest.name == "requirements.txt":
        m = _REQ_LINE.search(text)
        return (m.group(1) or "").strip() if m else None
    if manifest.name == "pyproject.toml":
        reqs = _pyproject_requirements(text)
        if reqs is None:
            # No TOML parser (Python < 3.11 without tomli): drop the lists that
            # name "mcp" without being dependencies before matching.
            text = re.sub(r"(?ms)^\s*(?:keywords|classifiers)\s*=\s*\[.*?\]", "", text)
            m = _QUOTED_REQ.search(text) or _POETRY_REQ.search(text)
            if not m:
                return None
            spec = next((g for g in m.groups() if g is not None), "")
            return "" if spec.strip() == "*" else spec.strip()
        for r in reqs:
            m = _REQ_LINE.match(r)
            if m:
                return (m.group(1) or "").strip()
        return None
    # setup.py: only install_requires / extras_require, not keywords=["mcp", ...].
    blocks = re.findall(r"(?s)(?:install_requires|extras_require)\s*=\s*([\[{].*?[\]}])", text)
    m = _QUOTED_REQ.search("\n".join(blocks))
    return (m.group(1) or "").strip() if m else None


def _tests_both_majors(manifest: Path) -> bool:
    """A pyproject that pins `mcp` to 1.x in one place and 2.x in another supports both on purpose.

    braintrustdata/braintrust-sdk-python: test groups with mcp==1.30.0 and mcp>=2.2,<3, and
    _server_v1.py next to _server_v2.py, so its v1 imports are the 1.x path, not a crash.
    Both pins have to be there: one uncapped requirement says nothing about intent.
    """
    if manifest.name != "pyproject.toml":
        return False
    try:
        reqs = _pyproject_requirements(manifest.read_text(encoding="utf-8", errors="ignore")) or []
    except OSError:
        return False
    specs = [(m.group(1) or "").strip() for m in map(_REQ_LINE.match, reqs) if m]
    return any(_V2_ONLY.search(s) for s in specs) and any(_CAPPED.search(s) and not _V2_ONLY.search(s) for s in specs)


def _capping_package(manifest: Path) -> tuple[str, bool] | None:
    """A package `manifest` also asks for that keeps mcp below 2, and whether it's sure to.

    (name, True): every release its requirement allows caps mcp.
    (name, False): only the newest allowed release does; resolvers pick that one
    today, but one that backtracks can reach an older, uncapped release.
    """
    try:
        text = manifest.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    if manifest.name == "requirements.txt":
        reqs = text.splitlines()
    elif manifest.name == "pyproject.toml":
        reqs = _pyproject_requirements(text, base_only=True) or []
    else:
        return None
    others: list[tuple[str, str, set[str]]] = []
    before_mcp: list[tuple[str, str, set[str]]] = []  # listed above `mcp`
    newest: str | None = None
    seen_mcp = False
    for req in reqs:
        req = req.split("#", 1)[0].strip()
        if not req or req.startswith("-") or "://" in req or " @ " in req:
            continue
        m = _REQ_NAME.match(req)
        if not m:
            continue
        name = re.sub(r"[._]", "-", m.group(1).lower())
        if name == "mcp":
            seen_mcp = True
            continue
        ranges = _CAPPING_PACKAGES.get(name)
        extras = {e.strip().lower() for e in (m.group(2) or "").split(",") if e.strip()}
        if ranges:
            if _always_caps(m.group(3).strip(), extras, ranges):
                return name, True
            # Only when listed above `mcp`: with `mcp` first, uv takes mcp 2.3.0 and backtracks
            # semantic-kernel, langchain-mcp-adapters and mcp-proxy-for-aws to uncapped releases.
            if newest is None and not seen_mcp and _newest_caps(m.group(3).strip(), extras, ranges):
                newest = name
            continue
        others.append((name, m.group(3).strip(), extras))
        if not seen_mcp:
            before_mcp.append(others[-1])
    # Not on the list: ask PyPI (skipped offline; any failure keeps the finding).
    looked_up = pypi_caps.first_capping(others)
    if looked_up and looked_up[1]:
        return looked_up
    if newest:
        return newest, False
    if looked_up and before_mcp:
        partial = pypi_caps.first_capping(before_mcp)
        # A partial reads "name version requires mcp<2"; the message wants the name.
        if partial:
            return partial[0].split(" ", 1)[0], False
    return None


def _declaring_manifest(path: Path, root: Path) -> tuple[Path, str] | None:
    d = path.parent
    while True:
        for name in _MANIFESTS:
            manifest = d / name
            if manifest.is_file():
                spec = _mcp_requirement(manifest)
                if spec is not None:
                    return manifest, spec
        if d == root or root not in d.parents:
            return None
        d = d.parent


def _lock_note(manifest: Path) -> str:
    """Say so when a lockfile next to the manifest pins mcp 1.x: `uv sync` users are fine, pip/uvx are not."""
    for lock in (manifest.parent / "uv.lock", manifest.parent / "poetry.lock"):
        try:
            text = lock.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        m = re.search(r'(?m)^name = "mcp"\nversion = "([^"]+)"', text)
        if m and m.group(1).split(".")[0] in ("0", "1"):
            tool = "uv sync" if lock.name == "uv.lock" else "poetry install"
            return f" ({lock.name} pins mcp {m.group(1)}, so `{tool}` is unaffected; pip and uvx installs are not)"
    return ""


def scan_sdk_v2_breakage(root: Path, trees: list[tuple[str, ast.Module]]) -> list[RepoIssue]:
    """One issue per manifest whose uncapped `mcp` lets a v1-only import crash on install."""
    by_manifest: dict[Path, tuple[str, str, int, str, str | None]] = {}
    for rel, tree in trees:
        hit = _first_removed_import(tree)
        if not hit:
            continue
        found = _declaring_manifest(root / rel, root)
        if not found:
            continue
        manifest, spec = found
        if _CAPPED.search(spec) or _tests_both_majors(manifest):
            continue
        capper = _capping_package(manifest)
        if capper and capper[1]:
            continue
        by_manifest.setdefault(manifest, (rel, spec, *hit, capper[0] if capper else None))
    issues = []
    for manifest, (rel, spec, line, what, held_by) in sorted(by_manifest.items()):
        req = f"mcp{spec}" if spec else "mcp"
        if "fastmcp" in what or "FastMCP" in what:
            fix = "migrate to MCPServer (`from mcp.server.mcpserver import MCPServer`)"
        elif what.startswith("@"):
            fix = "pass the handlers to the constructor (`Server(on_list_tools=...)`)"
        else:
            fix = "migrate the import"
        if _V2_ONLY.search(spec):
            bound = ""
        elif re.search(r"<\s*=?\s*[2-9]", spec):
            bound = ", which allows mcp 2.x"
        else:
            bound = " with no upper bound"
        bound += _lock_note(manifest)
        crash = f"{'AttributeError' if what.startswith('@') else 'ImportError'}"
        if held_by:
            # chainlit's newest release requires mcp<2, so pip and uv install mcp 1.30
            # in either order, but chainlit<2.4 allows mcp 2.x (mcp-for-beginners 09-CaseStudy).
            issues.append(RepoIssue(
                "sdk_v2",
                f"{rel}:{line} `{what}` was removed in mcp 2.x, and {manifest.relative_to(root).as_posix()} asks for "
                f"'{req}'{bound}. The newest {held_by} requires mcp<2, so pip and uv install mcp 1.x today, "
                f"but older {held_by} releases the manifest also allows don't, so a resolver can still pick mcp 2.x "
                f"and the server would fail to start with an {crash}. Pin 'mcp<2' (or a {held_by} range that caps it), "
                f"or {fix}: {_MIGRATION_URL}",
                "warning", file=rel, line=line,
            ))
            continue
        issues.append(RepoIssue(
            "sdk_v2",
            f"{rel}:{line} `{what}` was removed in mcp 2.x, and {manifest.relative_to(root).as_posix()} asks for "
            f"'{req}'{bound}, so a fresh install gets mcp 2.x and the server fails to start "
            f"with an {'AttributeError' if what.startswith('@') else 'ImportError'}. Pin 'mcp<2', or {fix}: {_MIGRATION_URL}",
            "error", file=rel, line=line,
        ))
    return issues
