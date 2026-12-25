"""Compares a current Report's per-tool parameter signatures against a
previously saved `--json` run to catch a breaking schema change an agent
that already learned the old shape wouldn't expect: a tool that's gone, a
parameter that's gone, a parameter that's newly required, or a parameter
whose type no longer accepts what it used to.

Deliberately doesn't fold into the quality/security scores: those are
properties of a single snapshot, this is a property of *two* snapshots
compared — a fundamentally different kind of question, with its own
`--fail-on-breaking-change` exit code instead of `--fail-under`.

Python, TypeScript and Go since v1.27.0, Rust since v1.30.0. A tool's parameters are compared only
when both runs actually read them (`params_tracked`): a TS/Go tool in a
baseline written before v1.27.0, or one whose schema couldn't be resolved,
is skipped rather than compared as if it had no parameters.

Types are compared for Python only, and only when both sides are made of
built-in types. A class, an alias or a TypeVar can stand for anything, so a
parameter that uses one is skipped. So is one that a baseline from an older
version has no type for. A type that accepts more than before isn't a change.

Coverage is symmetric within Python too now: both the decorator/class-based
styles and the raw `Tool(inputSchema=...)` constructor style populate
`param_names`/`required_param_names` (analyzer.py resolves the latter
statically from the schema dict, falling back to empty when a property name
isn't resolvable). A one-sided real bug lived here before that fix: baseline
captured with one style and current captured with the other style could
report every unchanged shared parameter as `param_removed`, because "empty"
was silently conflated with "genuinely no parameters" instead of "coverage
unknown" (reported by Edward Izgorodin, github.com/modelcontextprotocol/
modelcontextprotocol#3322).

That fix still leaves param_names itself an incomplete subset whenever a
property name isn't a string literal (e.g. a variable used as a dict key) —
a genuinely-present parameter the analyzer just couldn't attribute a name
to. Diffing against a baseline that *did* see that name then reports it as
"removed": a second, related false positive Edward found once the first was
fixed. Guarded the same way required-ness already was: current.param_names
must be a complete snapshot before a name absent from it is trusted as
actually gone. A legacy baseline predating the `param_names_complete` field
defaults to complete, matching its pre-existing (correct) behavior.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

from .analyzer import ToolFinding


@dataclass
class SchemaChange:
    tool: str
    change: str  # "tool_removed" | "param_removed" | "param_newly_required" | "param_type_changed"
    detail: str
    severity: str  # "error" (breaking) | "info" (safe addition, not currently emitted)


# Built-in types, by the name they're compared under. `typing` spells some of them differently.
_KNOWN_TYPES = {
    "str": "str", "int": "int", "float": "float", "bool": "bool", "None": "None",
    "list": "list", "List": "list", "dict": "dict", "Dict": "dict", "Any": "Any",
}


def _parse_type(node: ast.expr) -> list[tuple[str, list[ast.expr]]] | None:
    """The alternatives of an annotation as (type, arguments), or None if part of it isn't a built-in type."""
    if isinstance(node, ast.Constant):
        if node.value is None:
            return [("None", [])]
        if isinstance(node.value, str):  # a quoted annotation
            try:
                return _parse_type(ast.parse(node.value, mode="eval").body)
            except SyntaxError:
                return None
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _parse_union([node.left, node.right])
    args: list[ast.expr] = []
    if isinstance(node, ast.Subscript):
        args = list(node.slice.elts) if isinstance(node.slice, ast.Tuple) else [node.slice]
        node = node.value
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in ("typing", "t"):
        name = node.attr
    elif isinstance(node, ast.Name):
        name = node.id
    else:
        return None
    if args and name == "Annotated":
        return _parse_type(args[0])
    if args and name == "Optional":
        return _parse_union([args[0], ast.Constant(None)])
    if args and name == "Union":
        return _parse_union(args)
    if args and name == "Literal":
        kinds = {type(a.value).__name__ if isinstance(a, ast.Constant) else "" for a in args}
        kinds = {"None" if k == "NoneType" else k for k in kinds}
        return [(k, []) for k in sorted(kinds)] if kinds <= {"str", "int", "bool", "None"} else None
    return [(_KNOWN_TYPES[name], args)] if name in _KNOWN_TYPES else None


def _parse_union(nodes: list[ast.expr]) -> list[tuple[str, list[ast.expr]]] | None:
    alternatives: list[tuple[str, list[ast.expr]]] = []
    for node in nodes:
        parsed = _parse_type(node)
        if parsed is None:
            return None
        alternatives += parsed
    return alternatives


def _still_accepts(current: ast.expr, baseline: ast.expr) -> bool:
    """Whether `current` takes every value `baseline` took. True when that can't be told."""
    old, new = _parse_type(baseline), _parse_type(current)
    if old is None or new is None or any(name == "Any" for name, _ in old + new):
        return True
    return all(
        any(
            (name == new_name or (name, new_name) == ("int", "float"))
            # `list` next to `list[int]` says nothing about the items, so only two full types are compared.
            and (len(args) != len(new_args) or all(map(_still_accepts, new_args, args)))
            for new_name, new_args in new
        )
        for name, args in old
    )


def _type_changed(baseline: str, current: str) -> bool:
    try:
        old, new = (ast.parse(t, mode="eval").body for t in (baseline, current))
    except SyntaxError:
        return False
    return not _still_accepts(new, old)


def compute_schema_diff(baseline: dict, current_tools: list[ToolFinding]) -> list[SchemaChange]:
    changes: list[SchemaChange] = []
    baseline_tools = {t["name"]: t for t in baseline.get("tools", [])}
    current_by_name = {t.name: t for t in current_tools}

    for name, base_tool in baseline_tools.items():
        if name not in current_by_name:
            changes.append(SchemaChange(
                name, "tool_removed",
                "This tool existed in the baseline and is gone now — an agent that already "
                "learned it can no longer call it.",
                "error",
            ))
            continue

        current = current_by_name[name]
        base_tracked = base_tool.get("params_tracked")
        if base_tracked is None:  # baseline from before v1.27.0: only Python was read
            base_tracked = not str(base_tool.get("file", "")).endswith(
                (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs"))
        if not (base_tracked and current.params_tracked):
            continue
        base_params = set(base_tool.get("param_names", []))
        current_params = set(current.param_names)
        base_required = set(base_tool.get("required_param_names", []))
        current_required = set(current.required_param_names)

        if current.param_names_complete:
            for removed in sorted(base_params - current_params):
                changes.append(SchemaChange(
                    name, "param_removed",
                    f"Parameter '{removed}' existed in the baseline and is gone now — a caller "
                    "still passing it will get rejected.",
                    "error",
                ))

        for newly_required in sorted(current_required - base_required):
            changes.append(SchemaChange(
                name, "param_newly_required",
                f"Parameter '{newly_required}' is now required but wasn't in the baseline "
                "(either brand new, or previously optional) — a caller built against the old "
                "schema may not supply it.",
                "error",
            ))

        base_types = base_tool.get("param_types") or {}  # not in a baseline from an older version
        for param in sorted(base_types.keys() & current.param_types.keys()):
            old, new = base_types[param], current.param_types[param]
            if _type_changed(old, new):
                changes.append(SchemaChange(
                    name, "param_type_changed",
                    f"Parameter '{param}' was `{old}` in the baseline and is `{new}` now — a value "
                    "that used to be valid can get rejected.",
                    "error",
                ))

    return changes
