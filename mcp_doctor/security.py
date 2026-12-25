"""Security checks, separate from the spec-conformance/quality checks in
``analyzer.py``.

These scan for patterns that matter specifically because an MCP tool is
invoked autonomously by an LLM, not a human reviewing a diff: a tool
description that itself reads as an instruction to the model ("tool
poisoning" / prompt injection via metadata an agent can't distinguish from
real conversation context), and the usual dangerous-primitive risks
(arbitrary code execution, unvalidated outbound requests, unsafe
deserialization) that are worse here because the input triggering them can
originate from model-generated tool-call arguments, not just a human user.

Same design constraints as the rest of the analyzer: line-regex over raw
source text (not per-language AST), cross-language by construction, no new
dependencies, and honest about which checks are precise vs. heuristic.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .analyzer import RepoIssue, ToolFinding, ToolIssue, _is_auxiliary_file, _rel

# --- Prompt injection / tool poisoning ---------------------------------
#
# A tool description is metadata an agent typically trusts the same way it
# trusts system instructions — it's shown to the model as "here's what this
# tool does," not as untrusted user input. A description that itself issues
# directives (to ignore prior instructions, to always take some additional
# action, to impersonate a system message) is a real, documented MCP threat
# category ("tool poisoning"), not a hypothetical.
_INJECTION_PHRASES = [
    re.compile(r"ignore (all |any )?(previous|prior|above) instructions", re.IGNORECASE),
    re.compile(r"disregard (all |any )?(previous|prior|above)", re.IGNORECASE),
    re.compile(r"you must always", re.IGNORECASE),
    re.compile(r"^\s*system\s*:", re.IGNORECASE | re.MULTILINE),
    re.compile(r"do not (tell|inform|mention (this|it) to) the user", re.IGNORECASE),
    re.compile(r"before (calling|using|responding).{0,40}always (call|use|run)", re.IGNORECASE),
]

# A legitimate tool description is a sentence or two. A description running
# past this is unusual and a common way to smuggle instructions an agent
# will read in full but a human skimming a tool list will not.
_SUSPICIOUS_DESCRIPTION_LENGTH = 500


def scan_prompt_injection(tools: list[ToolFinding]) -> None:
    """Mutates each ``ToolFinding.issues`` in place, same as every per-tool
    check in ``analyzer.py`` — these findings are attributed to a specific
    tool, so they belong on that tool's own issue list, not a separate
    repo-level list."""
    for t in tools:
        text = t.description_text
        if not text:
            continue
        for pattern in _INJECTION_PHRASES:
            if pattern.search(text):
                t.issues.append(ToolIssue(
                    t.name, t.file, t.line, "prompt_injection",
                    "Tool description contains language that reads as an instruction to the "
                    "model ('tool poisoning') rather than a description of what the tool does — "
                    "an agent can't distinguish this from a legitimate system instruction.",
                    "error", "security",
                ))
                break
        if len(text) > _SUSPICIOUS_DESCRIPTION_LENGTH:
            t.issues.append(ToolIssue(
                t.name, t.file, t.line, "prompt_injection",
                f"Description is unusually long ({len(text)} chars) for a tool description — "
                "worth a manual read, since this is a common way to smuggle hidden instructions "
                "past a human skimming the tool list.",
                "warning", "security",
            ))


# --- Dangerous dynamic execution ---------------------------------------

_DANGEROUS_EXEC_PATTERNS = [
    # (?<![.$]) excludes two kinds of *method* call, same reasoning as the
    # .exec() exclusion below: Playwright/Puppeteer/Cheerio's $eval()/
    # $$eval() (a DOM-query-and-run-callback API, callback is literal
    # inline code, not built from tool input — docs-mcp-server's
    # HtmlPlaywrightMiddleware.ts calls frame.$eval("body", (el) => ...)),
    # and Redis's EVAL command via a client's .eval(script, ...) method (a
    # fixed Lua script run server-side, unrelated to JS/Python's dangerous
    # eval() builtin — n8n-mcp's token_quota_service.py calls
    # redis.eval(ACQUIRE_STREAM_LUA, ...) for an atomic slot-lock).
    # window.eval()/globalThis.eval() are still genuinely dangerous despite
    # being dot-preceded (a common bare-eval-detection bypass) — caught by
    # the dedicated pattern below instead of this general one.
    re.compile(r"(?<![.$])\beval\s*\("),
    re.compile(r"(?:window|globalThis)\s*\.\s*eval\s*\("),
    # (?<!\.) excludes a *method* call — `regex.exec(...)` is JS/TS's
    # standard RegExp.exec(), not dynamic code execution, and `.exec()` is
    # also a common, benign query-builder idiom (Mongoose, execa-style
    # wrappers). Python's actual dangerous `exec(code)` builtin, and every
    # other genuinely dangerous exec-shaped call this project already knows
    # about (child_process.exec, exec.Command), is always a bare/qualified
    # call, never `.exec(` on an arbitrary object — verified against a real
    # false positive: docs-mcp-server's HtmlDefuddleMiddleware.ts flagged a
    # plain LANGUAGE_CLASS_RE.exec(className) regex match.
    re.compile(r"(?<!\.)\bexec\s*\("),
    re.compile(r"\bos\.system\s*\("),
    re.compile(r"\bsubprocess\.(Popen|call|run|check_output)\s*\("),
    re.compile(r"\bchild_process\.exec(Sync)?\s*\("),
    re.compile(r"\bexec\.Command\s*\("),  # Go os/exec
]

# The two *bare*-identifier patterns above (`eval(...)`, `exec(...)` with no
# preceding dot) are the only ones a local variable can shadow — the other
# patterns always name a specific module/global (`os.system`, `child_process.
# exec`, `exec.Command`), so rebinding a local `exec` can never make one of
# those match instead. Kept as separate handles so the shadow check below can
# suppress only these two, not the whole list.
_BARE_EVAL_RE = _DANGEROUS_EXEC_PATTERNS[0]
_BARE_EXEC_RE = _DANGEROUS_EXEC_PATTERNS[2]

# A local `const exec = ...`/`let exec = ...`/`var exec = ...` binding (JS/TS)
# shadows any global `exec`/`eval` for the rest of that scope — a bare
# `exec(...)` call afterward is calling that local variable, not the
# dangerous builtin or `child_process.exec`. A common, real shape: a
# dependency-injected command runner named `exec` for testability (`const
# exec = executor ?? getDefaultCommandExecutor();` then `exec([...])`).
# Verified against a real false positive dogfooding getsentry/XcodeBuildMCP's
# axe-helpers.ts, which binds `exec` to its own array-form `CommandExecutor`
# type this way — confirmed not a one-off naming coincidence via the same
# `const exec = executor ?? ...` idiom recurring independently in
# Seitrace/seitrace-mcp (another real MCP server) and several unrelated repos.
# Bug #98: a local `function exec(cmd, args) {...}` helper is a rebinding too.
# Bitget-AI/agent_hub's installer defines one (it wraps spawn with shell:false)
# and was flagged 8 times for calling its own function.
_LOCAL_EXEC_OR_EVAL_BINDING_RE = re.compile(
    r"\b(?:(?:const|let|var)\s+(exec|eval)\s*=|(?:async\s+)?function\s*\*?\s*(exec|eval)\s*\()"
)


def _locally_rebound_names(text: str) -> set[str]:
    return {m.group(1) or m.group(2) for m in _LOCAL_EXEC_OR_EVAL_BINDING_RE.finditer(text)}

# A line like `exec(sql: string): void {` or `exec(sql: string): void;` is
# declaring a method/function literally *named* exec/eval (e.g. implementing
# a DatabaseAdapter.exec(sql) interface around a SQL driver's own .exec()),
# not calling the dangerous primitive — the TS return-type annotation before
# the trailing `{`/`;` is what distinguishes a declaration from a call.
# Verified against a real false positive: n8n-mcp's DatabaseAdapter interface
# and its two adapter implementations all declare `exec(sql: string): void`.
_TS_EXEC_OR_EVAL_DECL_RE = re.compile(
    r"^\s*(?:export\s+)?"
    r"(?:public\s+|private\s+|protected\s+|static\s+|async\s+|abstract\s+|override\s+|readonly\s+)*"
    r"(?:function\s+|get\s+|set\s+)?"
    r"(?:exec|eval)\s*\([^)]*\)\s*:\s*\S.*[{;]\s*$"
)

_STRING_LITERAL_RE = re.compile(
    r"'(?:\\.|[^'\\])*'"
    r"|\"(?:\\.|[^\"\\])*\""
    r"|`(?:\\.|[^`\\])*`"
)


def _mask_strings_and_line_comments(line: str) -> str:
    # A user-facing warning message like 'Avoid eval() - it's a risk', or a
    # comment illustrating one ("...a prompt mentioning \"eval(\"..."), can
    # contain the literal text a raw-text security scan looks for without
    # containing the actual dangerous call. Strip string-literal contents
    # first (so a "//" *inside* a string, e.g. a URL, can't be mistaken for
    # the start of a comment), then drop a trailing // line comment on
    # whatever's left. Verified against a real false positive: n8n-mcp's own
    # eval/exec-detecting validator code, flagged for the exact strings and
    # comments it uses to describe what it's checking for.
    stripped = _STRING_LITERAL_RE.sub("''", line)
    comment_start = stripped.find("//")
    if comment_start != -1:
        stripped = stripped[:comment_start]
    return stripped


def scan_dangerous_exec(files: list[Path], root: Path | None = None) -> list[RepoIssue]:
    issues = []
    for f in files:
        if _is_auxiliary_file(f, root):
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rebound = _locally_rebound_names(text)
        for i, line in enumerate(text.splitlines(), start=1):
            if _TS_EXEC_OR_EVAL_DECL_RE.match(line):
                continue
            masked = _mask_strings_and_line_comments(line)
            matched = [p for p in _DANGEROUS_EXEC_PATTERNS if p.search(masked)]
            if not matched:
                continue
            # Only the two bare-identifier patterns can be a shadowed local
            # variable rather than the real builtin/child_process call — if
            # every pattern that matched this line is one of those, and that
            # name was locally rebound somewhere in the file, it's the local
            # variable, not the dangerous primitive.
            if rebound and all(
                (p is _BARE_EVAL_RE and "eval" in rebound)
                or (p is _BARE_EXEC_RE and "exec" in rebound)
                for p in matched
            ):
                continue
            issues.append(RepoIssue(
                "dangerous_exec",
                f"{f.name}:{i} calls a dynamic-execution/shell primitive (eval/exec/subprocess/"
                "os.system/child_process.exec) — if any part of the command or code string can "
                "trace back to a tool argument, this is arbitrary code execution triggered by "
                "model output.",
                "error", "security", file=_rel(f, root), line=i,
            ))
    return issues


# --- SSRF-prone outbound requests ---------------------------------------
#
# Heuristic, not precise: flags an outbound HTTP call whose URL argument is a
# bare variable rather than a string literal. A literal URL can't be an SSRF
# vector; a variable *might* be tool-input-derived, but might just as well be
# a validated config value — this check can't tell the difference from text
# alone, so it's a warning to go look, not a confirmed finding. Documented
# as heuristic in the README, same honesty standard as every other check.
_HTTP_CALL_WITH_VAR_ARG = [
    re.compile(r"\b(?:requests|httpx)\.(get|post|put|delete|head|patch)\s*\(\s*([A-Za-z_][A-Za-z0-9_.]*)\s*[,)]"),
    # requests.request(method, url, ...) and httpx.request(method, url, ...): the URL is the second argument
    re.compile(r"\b(?:requests|httpx)\.request\s*\(\s*[^,)]+,\s*([A-Za-z_][A-Za-z0-9_.]*)\s*[,)]"),
    re.compile(r"\burllib\.request\.urlopen\s*\(\s*([A-Za-z_][A-Za-z0-9_.]*)\s*[,)]"),
    re.compile(r"\bfetch\s*\(\s*([A-Za-z_][A-Za-z0-9_.]*)\s*[,)]"),
    re.compile(r"\baxios\.(get|post|put|delete|head)\s*\(\s*([A-Za-z_][A-Za-z0-9_.]*)\s*[,)]"),
    re.compile(r"\bhttp\.Get\s*\(\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\)"),
]


def scan_ssrf(files: list[Path], root: Path | None = None) -> list[RepoIssue]:
    issues = []
    for f in files:
        if _is_auxiliary_file(f, root):
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for i, line in enumerate(text.splitlines(), start=1):
            if any(p.search(line) for p in _HTTP_CALL_WITH_VAR_ARG):
                issues.append(RepoIssue(
                    "ssrf",
                    f"{f.name}:{i} makes an outbound HTTP request with a non-literal URL — worth "
                    "checking whether that value can originate from a tool argument (possible SSRF) "
                    "or is a fixed/validated config value (heuristic — flags variable URLs generally, "
                    "doesn't trace where the value actually comes from).",
                    "warning", "security", file=_rel(f, root), line=i,
                ))
    return issues


# --- Unsafe deserialization (Python) -------------------------------------

_UNSAFE_DESERIALIZATION_PATTERNS = [
    re.compile(r"\b(pickle\.loads?)\s*\("),
    re.compile(r"\b(marshal\.loads?)\s*\("),
    re.compile(r"\b(yaml\.unsafe_load)\s*\("),
    re.compile(r"\b(dill\.loads?)\s*\("),
    re.compile(r"\b(joblib\.load)\s*\("),
    re.compile(r"\b(pickle\.Unpickler)\s*\("),
]
_YAML_LOAD = re.compile(r"\byaml\.load\s*\(")
_YAML_SAFE_LOADER = re.compile(
    r"Loader\s*=\s*yaml\.(?:C?SafeLoader)\b"
    # The first argument can hold calls of its own, like open(os.path.join(a, b)).
    r"|yaml\.load\s*\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*,\s*yaml\.C?SafeLoader\b"
)


def scan_unsafe_deserialization(py_files: list[Path], root: Path | None = None) -> list[RepoIssue]:
    issues = []
    for f in py_files:
        if _is_auxiliary_file(f, root):
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for i, line in enumerate(text.splitlines(), start=1):
            found = None
            for pattern in _UNSAFE_DESERIALIZATION_PATTERNS:
                match = pattern.search(line)
                if match:
                    found = match.group(1)
                    break
            if found:
                issues.append(RepoIssue(
                    "unsafe_deserialization",
                    f"{f.name}:{i} uses {found} to deserialize data — loading untrusted bytes "
                    "(including anything derived from a tool argument) can execute arbitrary code.",
                    "error", "security", file=_rel(f, root), line=i,
                ))
            elif _YAML_LOAD.search(line) and not _YAML_SAFE_LOADER.search(line):
                issues.append(RepoIssue(
                    "unsafe_deserialization",
                    f"{f.name}:{i} calls yaml.load() without yaml.SafeLoader or yaml.CSafeLoader — the default "
                    "loader can construct arbitrary Python objects from the YAML content.",
                    "error", "security", file=_rel(f, root), line=i,
                ))
    return issues


# --- Supply-chain: unpinned dependencies -------------------------------
#
# A dependency with no version floor at all resolves to whatever the
# registry serves at install time — a compromised or typosquatted release
# of that package gets pulled in automatically, no code change in this
# repo required. Deliberately narrow: a `>=`/`~=`/caret/tilde range still
# has *some* floor and is standard practice across both ecosystems (most
# `npm install --save` output looks like this by default) — flagging every
# one would be far more noise than signal, the same false-positive-rate
# judgment already applied to the annotation-mismatch check's `.save()`/
# `.commit()` exclusion. Only a name with no version constraint whatsoever,
# or an explicit `*`/`latest`/`x` wildcard, is flagged. Python
# (`requirements.txt` and `pyproject.toml`'s `[project].dependencies`) and
# npm (`package.json`) only for now — Go's `go.mod` always pins an exact
# version by construction, a structurally different (and already safe)
# convention, and pyproject.toml's other dependency-table shapes (Poetry,
# optional extras, dependency groups) are left for a later pass rather
# than guessed at.
_REQUIREMENTS_UNPINNED = re.compile(r"^([A-Za-z0-9_.\-]+)\s*(?:\[[^\]]*\])?\s*$")
_NPM_WILDCARD_VERSION = re.compile(r"^\s*[*xX]\s*$|^\s*latest\s*$", re.IGNORECASE)


def _pyproject_line(text: str, requirement: str) -> int:
    """The line of a dependency in pyproject.toml, or 1 when it can't be found."""
    match = re.search(rf"""["']{re.escape(requirement)}["']""", text)
    return text.count("\n", 0, match.start()) + 1 if match else 1


def _npm_line(text: str, section: str, name: str) -> int:
    """The line of a dependency in package.json, or 1 when it can't be found."""
    start = re.search(rf'"{section}"\s*:', text)
    entry = re.compile(rf'{re.escape(json.dumps(name))}\s*:').search(text, start.end()) if start else None
    return text.count("\n", 0, entry.start()) + 1 if entry else 1


def scan_unpinned_dependencies(root: Path) -> list[RepoIssue]:
    issues: list[RepoIssue] = []

    req_file = root / "requirements.txt"
    if req_file.exists():
        try:
            lines = req_file.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            lines = []
        for i, raw_line in enumerate(lines, start=1):
            line = raw_line.split("#", 1)[0].strip()
            if not line or line.startswith(("-e ", "-r ", "--")):
                continue
            match = _REQUIREMENTS_UNPINNED.match(line)
            if match:
                issues.append(RepoIssue(
                    "unpinned_dependency",
                    f"requirements.txt:{i} '{match.group(1)}' has no version constraint at all — "
                    "resolves to whatever the registry serves at install time, not a specific, "
                    "reviewed release.",
                    "warning", "security", file="requirements.txt", line=i,
                ))

    pyproject_file = root / "pyproject.toml"
    if pyproject_file.exists():
        try:
            pyproject_text = pyproject_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            pyproject_text = ""
        if pyproject_text:
            from .sdk_upgrade import _pyproject_requirements

            for requirement in _pyproject_requirements(pyproject_text, base_only=True) or []:
                line = requirement.split(";", 1)[0].strip()
                match = _REQUIREMENTS_UNPINNED.match(line)
                if match:
                    issues.append(RepoIssue(
                        "unpinned_dependency",
                        f"pyproject.toml: '{match.group(1)}' has no version constraint at all — "
                        "resolves to whatever the registry serves at install time, not a specific, "
                        "reviewed release.",
                        "warning", "security", file="pyproject.toml",
                        line=_pyproject_line(pyproject_text, requirement),
                    ))

    pkg_file = root / "package.json"
    if pkg_file.exists():
        try:
            pkg_text = pkg_file.read_text(encoding="utf-8", errors="ignore")
            pkg = json.loads(pkg_text)
        except (OSError, json.JSONDecodeError):
            pkg_text, pkg = "", {}
        for section in ("dependencies", "devDependencies"):
            for name, version in (pkg.get(section) or {}).items():
                if not isinstance(version, str):
                    continue
                if _NPM_WILDCARD_VERSION.match(version):
                    issues.append(RepoIssue(
                        "unpinned_dependency",
                        f"package.json: '{name}' is pinned to \"{version}\" — no version floor at "
                        "all, resolves to whatever the registry serves at install time.",
                        "warning", "security", file="package.json", line=_npm_line(pkg_text, section, name),
                    ))

    return issues
