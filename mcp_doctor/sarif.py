"""Render an analyzer.Report as SARIF 2.1.0, the format GitHub code scanning reads.

Only findings with a file and a line are included. "No LICENSE file" has no
line to point at, and code scanning can't show a result without one, so those
stay in the text and --json reports; ``unplaced`` says how many there were.
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import quote

from . import breakages as _breakages
from .analyzer import Report

_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"
_HOME = "https://github.com/vishalhabib99/mcp-doctor"

# check -> (title, what it means and what to do). A check missing here still gets
# a rule, named after itself; tests/test_sarif.py fails so it's noticed.
RULES: dict[str, tuple[str, str]] = {
    "annotation_contradiction": (
        "Tool annotations contradict each other",
        "readOnlyHint and destructiveHint can't both be true. Keep the one that matches what the tool does.",
    ),
    "annotation_mismatch": (
        "Tool is marked read-only but changes something",
        "A client may skip its approval prompt for a read-only tool. Remove readOnlyHint, or the write.",
    ),
    "bare_except": (
        "Bare except hides every error",
        "It also catches cancellation. Catch the exceptions you expect, or `Exception`.",
    ),
    "dangerous_exec": (
        "Runs a command or code",
        "Check that no part of the command or code can come from a tool argument, which the model writes.",
    ),
    "description": (
        "Tool description is missing or too short",
        "The description is how an agent decides when to call a tool. Say what it does and when to use it.",
    ),
    "error_handling": (
        "Tool doesn't handle its own errors",
        "Catch the failures you expect and return a message that tells the model what to do next.",
    ),
    "indistinguishable_description": (
        "Two tools can't be told apart",
        "An agent picks a tool by its description. Say what makes each one different.",
    ),
    "none_default_type": (
        "Null default on a type that doesn't allow null",
        "The schema advertises a null default that the server rejects. Type the parameter `T | None`.",
    ),
    "param_docs": (
        "Tool parameters have no description",
        "Describe each parameter in the schema so an agent knows what to send.",
    ),
    "prompt_injection": (
        "Tool description may instruct the model",
        "A description should say what the tool does, not tell the model how to behave.",
    ),
    "sdk_v2": (
        "Server may not start with mcp 2.x",
        "It uses something that mcp 2.x removed. Pin `mcp<2`, or migrate it.",
    ),
    "secrets": (
        "Looks like a hardcoded credential",
        "Read it from the environment. If it's real, replace it with a new one, since it stays in git history.",
    ),
    "ssrf": (
        "Requests a URL held in a variable",
        "Check whether the URL can come from a tool argument. If it can, allow only the hosts you expect.",
    ),
    "stdout_write": (
        "Writes to stdout on a stdio server",
        "Over stdio, stdout carries the protocol. Write to stderr or use logging.",
    ),
    "types": (
        "Tool parameters have no type",
        "Add type annotations so the schema tells an agent what to send.",
    ),
    "unpinned_dependency": (
        "Dependency has no version limit",
        "Set a version, so an install can't pick up a release nobody reviewed.",
    ),
    "unsafe_deserialization": (
        "Loads data in a way that can run code",
        "Use a safe loader or a plain format such as JSON for data you don't control.",
    ),
    "url_format_hint": (
        "URL parameter has no format hint",
        "Add `format: \"uri\"` to the parameter's schema.",
    ),
}


def _repo_prefix(root: Path) -> str:
    """Path from the git repo's top folder to the scanned one, "" when they're the same.

    Code scanning matches paths from the top of the repo, and a server is often
    in a subfolder of it.
    """
    root = root.resolve()
    for folder in (root, *root.parents):
        # A file, not a folder, in a git worktree or submodule.
        if (folder / ".git").exists():
            rel = root.relative_to(folder).as_posix()
            return "" if rel == "." else rel + "/"
    return ""


def _located(report: Report) -> list[tuple[str, str, int, str, str, str]]:
    """(check, file, line, severity, category, message) for each finding with a place in the code."""
    out = []
    for t in report.tools:
        for i in t.issues:
            if i.file:
                out.append((i.check, i.file, i.line, i.severity, i.category, f"{t.name}: {i.message}"))
    for r in report.repo_issues:
        if r.file:
            # The place is its own field here, so "server.py:21 calls ..." needn't repeat it.
            text = r.message
            for place in (r.file, r.file.rsplit("/", 1)[-1]):
                if text.startswith(f"{place}:{r.line} "):
                    text = text[len(f"{place}:{r.line} "):]
                    break
            out.append((r.check, r.file, r.line, r.severity, r.category, text[:1].upper() + text[1:]))
    # One function registered on two servers is one finding.
    return list(dict.fromkeys(out))


def unplaced(report: Report) -> int:
    """How many findings have no file to point at, so aren't in the SARIF output."""
    return sum(not r.file for r in report.repo_issues) + sum(not i.file for t in report.tools for i in t.issues)


def _rule(check: str, category: str) -> dict:
    title, advice = RULES.get(check, (check.replace("_", " ").capitalize(), "See the finding's message."))
    kind = _breakages.KINDS.get(check)
    if kind:
        advice = f"This can break an agent: {kind.breaks}. {advice}"
    return {
        "id": check,
        "name": "".join(w.capitalize() for w in check.split("_")),
        "shortDescription": {"text": title},
        "fullDescription": {"text": advice},
        "help": {"text": advice},
        "helpUri": f"{_HOME}#readme",
        "properties": {"tags": ["mcp", category]},
    }


def render_sarif(report: Report, root: Path, version: str) -> str:
    findings = _located(report)
    # Errors first: code scanning shows a limited number of results.
    findings.sort(key=lambda f: (f[3] != "error", f[1], f[2], f[0]))
    rule_index: dict[str, int] = {}
    rules = []
    results = []
    prefix = _repo_prefix(root)
    for check, file, line, severity, category, message in findings:
        if check not in rule_index:
            rule_index[check] = len(rules)
            rules.append(_rule(check, category))
        results.append({
            "ruleId": check,
            "ruleIndex": rule_index[check],
            "level": "error" if severity == "error" else "warning",
            "message": {"text": message},
            "locations": [{
                "physicalLocation": {
                    "artifactLocation": {"uri": quote(prefix + file), "uriBaseId": "%SRCROOT%"},
                    "region": {"startLine": max(line, 1)},
                },
            }],
        })
    return json.dumps({
        "$schema": _SCHEMA,
        "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {
                "name": "mcp-doctor", "version": version, "informationUri": _HOME, "rules": rules,
            }},
            "results": results,
        }],
    }, indent=2)
