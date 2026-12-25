"""Static analysis of MCP (Model Context Protocol) server implementations.

Walks a Python codebase, finds tool definitions authored with the FastMCP
decorator style (``@mcp.tool()``), FastMCP's direct-call style
(``provider.tool(some_func, name="...", description="...")`` — one of
FastMCP's own documented calling patterns for ``.tool()``, distinct from
using it as a decorator; verified real on ``qdrant/mcp-server-qdrant``, the
official Qdrant MCP server), the low-level SDK style
(``Tool(name=..., description=..., inputSchema=...)``), or a class-based
registry (``class XyzTool(Tool):`` with an ``apply()`` method as the handler
— verified against ``oraios/serena``, 28k+ stars: the tool name comes from
the class name itself, stripped of a trailing "Tool" and snake_cased, and
the description is the class's own docstring rather than any decorator
argument), and scores them. For the low-level SDK style, an ``inputSchema``
property may itself be built by a shared zero-arg helper function
(``"paper_id": _paper_id_property()``) or spread in from one
(``**_page_properties()``) rather than written inline — verified against
``blazickjp/arxiv-mcp-server`` — and is resolved the same way rather than
being reported as undocumented.
against a set of conformance and quality checks that matter for an agent
actually calling the tool at runtime: does it have a description an LLM
can act on, are parameters documented and typed, does it handle errors
instead of leaking stack traces back to the model, is it documented for
humans in the README.
"""

from __future__ import annotations

import ast
import hashlib
import re
import unicodedata
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Union


def parse_python(source: str, filename: str) -> ast.Module:
    """ast.parse without the warnings Python's compiler prints for the user's
    code (invalid escape sequences, `is` with a literal, ...) — they went to
    stderr mid-report and are about the scanned server, not a finding."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        warnings.simplefilter("ignore", DeprecationWarning)  # 3.10/3.11 spelling of invalid escapes
        return ast.parse(source, filename=filename)


SECRET_PATTERN = re.compile(
    # The optional `: &str` / `: &'static str` is Rust's `const API_KEY: &str = "..."`.
    r"""(api[_-]?key|secret|token|password|access[_-]?key)(?:\s*:\s*&(?:'static\s+)?str)?\s*=\s*["'](?=[^"']*\d)[A-Za-z0-9_\-/+]{12,}["']""",
    re.IGNORECASE,
)

FASTMCP_DECORATOR_NAMES = {"tool"}

# Spec: https://modelcontextprotocol.io/specification/2026-07-28/server/tools#tool-names
# "Tool names SHOULD be between 1 and 128 characters... allowed characters: A-Z, a-z,
# 0-9, _, -, . ... SHOULD NOT contain spaces, commas... SHOULD be unique within a server."
VALID_TOOL_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")

# A tool whose own description says it's deprecated is a compatibility shim,
# not something a maintainer would reasonably keep advertising in the
# README's tool list — flagging it as an undocumented gap would push toward
# documenting a tool the project is actively trying to phase out. Verified
# against a real false positive dogfooding firecrawl/firecrawl-mcp-server:
# `firecrawl_extract`'s description opens with "Deprecated compatibility
# entry point. Use firecrawl_scrape..." and is correctly absent from the
# README's tool list, which only documents the current surface.
_DEPRECATED_RE = re.compile(r"\bdeprecated\b", re.IGNORECASE)

_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")


def _readme_and_linked_docs_text(readme: Path, root: Path) -> str:
    """The README's own text, plus the text of any local .md file it links
    to directly (one hop, not transitive) — a large project commonly
    factors its actual content (a full tool/feature list, in particular)
    out into a linked doc rather than inlining it, and a tool name search
    that only reads the README itself would call every one of those tools
    undocumented. Verified against a real false positive dogfooding the
    official `modelcontextprotocol/servers` `everything` reference server:
    its README says outright "A complete list of the registered MCP
    primitives... can be found in the Server Features document" and links
    `docs/features.md`, which does list every tool by its exact name — the
    README itself never repeats them.

    Only same-repo relative links are followed (no http(s)/mailto, no
    escaping the repo root via `..`) — this reads local documentation the
    project itself ships, not arbitrary URLs."""
    text = readme.read_text(encoding="utf-8", errors="ignore")
    combined = [text]
    root_resolved = root.resolve()
    for match in _MD_LINK_RE.finditer(text):
        target = match.group(1).split("#", 1)[0].strip()
        if not target.lower().endswith(".md") or "://" in target or target.startswith("mailto:"):
            continue
        candidate = (readme.parent / target).resolve()
        if root_resolved not in candidate.parents and candidate != root_resolved:
            continue
        if not candidate.is_file():
            continue
        try:
            combined.append(candidate.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue
    return "\n".join(combined)


def description_display_width(text: str) -> int:
    """Terminal/`wcwidth`-style display width: a Wide or Fullwidth character
    (CJK and similar dense scripts, per Unicode's own East Asian Width
    property) counts as 2 columns, everything else as 1 — the standard
    convention terminals already use to size text, reused here so the
    length-based description-quality heuristic below isn't calibrated to
    English's character density alone. Found on a real repo,
    `xpzouying/xiaohongshu-mcp`: complete, well-formed Chinese descriptions
    (e.g. "检查小红书登录状态", 9 characters, a full sentence) were read as
    artificially short — 9 raw characters undercounts how much a CJK
    character actually conveys relative to a Latin one, while display width
    (18) reflects it fairly without guessing at a language-specific
    conversion factor."""
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in text)


@dataclass
class ToolIssue:
    tool: str
    file: str
    line: int
    check: str
    message: str
    severity: str  # "error" | "warning"
    category: str = "quality"  # "quality" | "security"


@dataclass
class ToolFinding:
    name: str
    file: str
    line: int
    has_description: bool
    description_len: int
    description_display_width: int
    param_count: int
    typed_param_count: int
    has_docstring_params: bool
    has_try_except: bool
    has_bare_except: bool
    description_text: str = ""
    issues: list[ToolIssue] = field(default_factory=list)
    # Python-only for now — populated in _analyze_function_as_tool (every
    # decorator/class-based registration style funnels through it) and in
    # _find_lowlevel_tools for the raw Tool(inputSchema=...) constructor
    # style, whenever every property name is statically resolvable. Used by
    # schema_diff.py to catch a breaking change between two runs. Empty for
    # TS/Go tools, and for a raw-schema tool with an unresolvable property,
    # same incremental language-by-language pattern as everything else here;
    # comparing empty-to-empty across two runs is a natural no-op, not a
    # false positive.
    param_names: list[str] = field(default_factory=list)
    required_param_names: list[str] = field(default_factory=list)
    # True unless a raw-schema property name couldn't be resolved to a string
    # literal (e.g. a variable used as a dict key), in which case param_names
    # itself is a known-incomplete subset of the tool's real parameters —
    # schema_diff.py must not treat a name missing from an incomplete list as
    # removed, only as "not statically visible" (reported by Edward
    # Izgorodin, github.com/modelcontextprotocol/modelcontextprotocol#3322).
    param_names_complete: bool = True
    # Whether param_names/required_param_names were extracted at all. TS and Go
    # tools fill them since v1.27.0 when their schema resolves; a tool whose
    # schema couldn't be read (or a baseline written before that) says False,
    # and schema_diff.py then skips its parameter checks rather than read
    # "unknown" as "no parameters".
    params_tracked: bool = True
    # The declared type of each parameter that has one, as a Python annotation.
    # Python only for now. schema_diff.py compares it between two runs.
    param_types: dict[str, str] = field(default_factory=dict)


@dataclass
class RepoIssue:
    check: str
    message: str
    severity: str
    category: str = "quality"  # "quality" | "security"
    # Path from the scanned folder, and line. Empty for a finding about the
    # whole repo, such as a missing LICENSE.
    file: str = ""
    line: int = 0


def _rel(path: Path, root: Path | None) -> str:
    return path.relative_to(root).as_posix() if root else path.name


def _grade_for_percent(pct: float) -> str:
    if pct >= 90:
        return "A"
    if pct >= 80:
        return "B"
    if pct >= 70:
        return "C"
    if pct >= 60:
        return "D"
    return "F"


@dataclass
class Report:
    tools: list[ToolFinding]
    repo_issues: list[RepoIssue]
    score: int
    max_score: int
    security_score: int = 0
    security_max_score: int = 1

    @property
    def graded(self) -> bool:
        """False when no tools were found. The quality score is then only the
        repo-level checks, so a 100%/A would read as a verdict on tools nobody
        saw (bug #102: bytebase/dbhub names its tools at runtime, scanned as
        0 tools, and printed 100%/A and passed --fail-under)."""
        return bool(self.tools)

    @property
    def grade(self) -> str:
        if self.max_score == 0 or not self.graded:
            return "N/A"
        return _grade_for_percent(self.score / self.max_score * 100)

    @property
    def percent(self) -> int:
        if self.max_score == 0:
            return 0
        return round(self.score / self.max_score * 100)

    @property
    def security_grade(self) -> str:
        if self.security_max_score == 0:
            return "N/A"
        return _grade_for_percent(self.security_score / self.security_max_score * 100)

    @property
    def security_percent(self) -> int:
        if self.security_max_score == 0:
            return 0
        return round(self.security_score / self.security_max_score * 100)


_ARGS_HEADING = re.compile(r"^#{0,6}\s*\*{0,2}(Args|Arguments|Params|Parameters)\*{0,2}:\*{0,2}\s*$")
_END_HEADING = re.compile(r"^#{0,6}\s*\*{0,2}(Returns|Raises|Yields|Examples?)\*{0,2}:?\*{0,2}\s*$")


def _get_docstring_sections(docstring: str | None) -> set[str]:
    if not docstring:
        return set()
    params = set()
    in_args = False
    heading_indent = 0
    lines = docstring.splitlines()
    for i, line in enumerate(lines):
        stripped = line.strip()
        if _ARGS_HEADING.match(stripped):
            in_args = True
            heading_indent = len(line) - len(line.lstrip())
            continue
        if in_args:
            if not stripped:
                # A blank line between entries is common in Google style
                # (jadx-mcp-server's search_classes); the section only ends
                # at a blank line when what follows isn't indented under the
                # heading anymore.
                nxt = next((l for l in lines[i + 1:] if l.strip()), None)
                if nxt is None or len(nxt) - len(nxt.lstrip()) <= heading_indent or _END_HEADING.match(nxt.strip()):
                    in_args = False
                continue
            if _END_HEADING.match(stripped):
                in_args = False
                continue
            # allow a leading bullet marker ("- confirm: ..." / "* confirm: ...")
            m = re.match(r"^[-*]?\s*\**([A-Za-z_][A-Za-z0-9_]*)\**\s*(\(.*\))?\s*:", stripped)
            if m:
                params.add(m.group(1))
    return params


_SPHINX_PARAM = re.compile(r":param\s+([^:]+):")


def _get_sphinx_documented_params(docstring: str | None) -> set[str]:
    """reST/Sphinx-style `:param name: ...` or `:param type name: ...` lines,
    anywhere in the docstring (no dedicated heading, unlike the Google-style
    `Args:` section `_get_docstring_sections` looks for) — verified against
    `oraios/serena`'s own tool docstrings, which use this convention
    exclusively. Takes the last whitespace-separated token before the colon
    so an optional leading type doesn't get mistaken for the name."""
    if not docstring:
        return set()
    names = set()
    for m in _SPHINX_PARAM.finditer(docstring):
        tokens = m.group(1).split()
        if tokens:
            names.add(tokens[-1])
    return names


_NUMPY_UNDERLINE = re.compile(r"^-{3,}\s*$")
_NUMPY_PARAM_HEADINGS = {"parameters", "other parameters", "keyword arguments", "args", "arguments"}


def _get_numpy_documented_params(docstring: str | None) -> set[str]:
    """NumPy-style sections: a heading line underlined with dashes, then
    `name : type` (or `a, b : type`, or a bare `name`) at the heading's
    indent, with the description indented below. Only names under a
    Parameters-like heading count; the section ends at the next underlined
    heading. Verified against oaslananka/kicad-mcp-pro, which documents
    ~35 tools this way. No colon after the heading, so it never overlaps
    with the Google-style `Parameters:` that _get_docstring_sections reads."""
    if not docstring:
        return set()
    lines = docstring.splitlines()
    names: set[str] = set()
    in_params = False
    indent = 0
    for i, line in enumerate(lines):
        stripped = line.strip()
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if stripped and _NUMPY_UNDERLINE.match(nxt.strip()):
            in_params = stripped.lower() in _NUMPY_PARAM_HEADINGS
            indent = len(line) - len(line.lstrip())
            continue
        if not in_params or not stripped or _NUMPY_UNDERLINE.match(stripped):
            continue
        if len(line) - len(line.lstrip()) != indent:
            continue
        m = re.match(r"^\*{0,2}([A-Za-z_][A-Za-z0-9_]*(?:\s*,\s*\*{0,2}[A-Za-z_][A-Za-z0-9_]*)*)\s*(?::.*)?$", stripped)
        if m:
            names.update(n.strip().lstrip("*") for n in m.group(1).split(","))
    return names


def _field_call_has_description(node: ast.expr) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else None)
    if name != "Field":
        return False
    desc = _kwarg_str(node, "description")
    return bool(desc and desc.strip())


def _is_plain_string_metadata(e: ast.expr) -> bool:
    return isinstance(e, ast.Constant) and isinstance(e.value, str) and bool(e.value.strip())


def _annotated_elts_have_description(
    elts: list[ast.expr], alias_registry: dict[str, bool], plain_string_ok: bool = True
) -> bool:
    for i, e in enumerate(elts):
        if _field_call_has_description(e):
            return True
        # `Annotated[T, "text"]`: the first element is the type, so only
        # metadata after it counts. See _plain_string_docs_reach_model.
        if plain_string_ok and i > 0 and _is_plain_string_metadata(e):
            return True
        if isinstance(e, ast.Name) and alias_registry.get(e.id):
            return True
    return False


_JSON_SCHEMA_TYPES = {
    "string": "str", "integer": "int", "number": "float", "boolean": "bool",
    "array": "list", "object": "dict", "null": "None",
}


def _json_schema_type(prop: ast.expr | None) -> str | None:
    """The literal `"type"` of a JSON Schema property, as a Python annotation."""
    if not isinstance(prop, ast.Dict):
        return None
    for k, v in zip(prop.keys, prop.values):
        if isinstance(k, ast.Constant) and k.value == "type":
            names = v.elts if isinstance(v, ast.List) else [v]
            types = [_JSON_SCHEMA_TYPES.get(n.value) if isinstance(n, ast.Constant) else None for n in names]
            return " | ".join(types) if types and all(types) else None
    return None


def _annotation_base_name(annotation: ast.expr | None) -> str | None:
    if annotation is None:
        return None
    if isinstance(annotation, ast.Name):
        return annotation.id
    if isinstance(annotation, ast.Attribute):
        return annotation.attr
    return None


# Repo-local names for FastMCP's Context, e.g. `ScoreContext = Context[AppState, Any]`
# (tskovlund/mcp-score). Set per scan by analyze_repo via _collect_context_aliases.
# LangChain's `ToolRuntime` is injected and stripped from the tool schema the
# same way (MODSetter/SurfSense's `runtime: ToolRuntime` on every @tool).
_INJECTED_CONTEXT_TYPES = {"Context", "ToolRuntime"}
_CONTEXT_NAMES: set[str] = set(_INJECTED_CONTEXT_TYPES)


def _collect_context_aliases(trees: list[tuple[str, "ast.Module"]]) -> set[str]:
    """Module-level aliases of Context: `X = Context`, `X = Context[...]`,
    `X: TypeAlias = Context[...]` and `type X = Context[...]`. Name-based,
    like the rest of the Context handling."""
    names = set(_INJECTED_CONTEXT_TYPES)

    def base(value):
        if isinstance(value, ast.Subscript):
            value = value.value
        return _annotation_base_name(value)

    for _, tree in trees:
        for node in tree.body:
            target, value = None, None
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target, value = node.target, node.value
            elif type(node).__name__ == "TypeAlias":  # `type X = ...`, Python 3.12+
                target, value = node.name, node.value
            if isinstance(target, ast.Name) and base(value) in _INJECTED_CONTEXT_TYPES:
                names.add(target.id)
    return names


def _is_context_name(annotation: ast.expr | None) -> bool:
    if isinstance(annotation, ast.Subscript):  # Context[AppState, Any]
        annotation = annotation.value
    return _annotation_base_name(annotation) in _CONTEXT_NAMES


def _is_context_param(arg: ast.arg) -> bool:
    """A `Context`-typed parameter (`ctx: Context`, `mcp.server.fastmcp.Context`,
    `Context | None`, `Optional[Context]`) is injected by FastMCP at call time
    and stripped from the tool's exposed schema before it's ever built — same
    treatment as `self`/`cls`, not something an agent ever sees or documents.
    Name-based, like everywhere else here: doesn't verify the annotation
    actually resolves to fastmcp's Context class."""
    annotation = arg.annotation
    if _is_context_name(annotation):
        return True
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        return _is_context_name(annotation.left) or _is_context_name(annotation.right)
    if isinstance(annotation, ast.Subscript):
        base_name = _annotation_base_name(annotation.value)
        if base_name == "Optional":
            return _is_context_name(annotation.slice)
        if base_name == "Union":
            elts = annotation.slice.elts if isinstance(annotation.slice, ast.Tuple) else [annotation.slice]
            return any(_is_context_name(e) for e in elts)
    return False


def _param_documented_via_field(
    arg: ast.arg,
    default: ast.expr | None,
    alias_registry: dict[str, bool] | None = None,
    plain_string_ok: bool = True,
) -> bool:
    """Pydantic-style per-parameter docs: Annotated[T, Field(description=...)],
    `x: T = Field(description=...)`, or a type alias (possibly imported from another
    file) that itself resolves to one of those forms, e.g. `x: SomeFieldAlias = None`
    where `SomeFieldAlias = Annotated[str, Field(description=...)]` elsewhere.
    """
    alias_registry = alias_registry or {}
    annotation = arg.annotation
    if isinstance(annotation, ast.Name) and alias_registry.get(annotation.id):
        return True
    if isinstance(annotation, ast.Subscript):
        base = annotation.value
        base_name = base.attr if isinstance(base, ast.Attribute) else (base.id if isinstance(base, ast.Name) else None)
        if base_name == "Annotated":
            sl = annotation.slice
            elts = sl.elts if isinstance(sl, ast.Tuple) else [sl]
            if _annotated_elts_have_description(elts, alias_registry, plain_string_ok):
                return True
    return _field_call_has_description(default) if default is not None else False


def _has_plain_string_annotated_doc(arg: ast.arg) -> bool:
    annotation = arg.annotation
    if isinstance(annotation, ast.Subscript) and _annotation_base_name(annotation.value) == "Annotated":
        sl = annotation.slice
        elts = sl.elts if isinstance(sl, ast.Tuple) else [sl]
        return any(i > 0 and _is_plain_string_metadata(e) for i, e in enumerate(elts))
    return False


_OFFICIAL_SDK_SERVER_MODULES = ("mcp.server.fastmcp", "mcp.server.mcpserver")


def _plain_string_docs_reach_model(trees: list[tuple[str, ast.Module]]) -> bool:
    """Whether `Annotated[T, "text"]` becomes the parameter's description in
    the schema the model sees. Verified 2026-09-29 by listing a tool's
    inputSchema: standalone `fastmcp` 3.4.7 keeps the string as the
    description; the official SDK drops it in both 1.30 (`mcp.server.fastmcp`)
    and 2.1 (`mcp.server.mcpserver`), since pydantic ignores bare-string
    metadata. Hand-rolled frameworks that read it themselves exist too
    (mrexodia/ida-pro-mcp's zeromcp), so only a repo that uses the official
    SDK and never imports standalone fastmcp counts as dropping it. Repo-wide
    rather than per-file, because tool modules usually import the server
    instance from another file instead of the SDK directly."""
    official = standalone = False
    for _, tree in trees:
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and n.module:
                names = {a.name for a in n.names}
                if n.module == "fastmcp" or n.module.startswith("fastmcp."):
                    standalone = True
                elif n.module.startswith(_OFFICIAL_SDK_SERVER_MODULES) or (
                    n.module == "mcp.server" and names & {"FastMCP", "MCPServer", "fastmcp", "mcpserver"}
                ):
                    official = True
            elif isinstance(n, ast.Import):
                for a in n.names:
                    if a.name == "fastmcp" or a.name.startswith("fastmcp."):
                        standalone = True
                    elif a.name.startswith(_OFFICIAL_SDK_SERVER_MODULES):
                        official = True
    return standalone or not official


def _is_url_param_name(name: str) -> bool:
    """Name-based, like every other heuristic in this module: `url`/`icon_url`/
    `target_url` match (the token appears between underscores or at either
    end), `curl`/`hourly` don't (the token has to be a whole underscore-
    separated component, not a substring). A filter over URLs (`uri_pattern`,
    `url_glob`, `url_regex`) isn't a URL itself, so `format: "uri"` would be wrong."""
    tokens = name.lower().split("_")
    if tokens[-1] in _PATTERN_TOKENS:
        return False
    return "url" in tokens or "uri" in tokens


_PATTERN_TOKENS = {"pattern", "patterns", "glob", "regex", "re", "filter", "contains", "match"}


def _annotation_is_str_like(annotation: ast.expr | None) -> bool:
    """Whether a parameter's annotation resolves to `str`, unwrapping
    `str | None`, `Optional[str]`, `Union[str, ...]`, and `Annotated[str, ...]`
    — the same shapes `_annotation_is_str_like`'s callers care about, since a
    URL-shaped schema hint only makes sense on a string field."""
    if annotation is None:
        return False
    if isinstance(annotation, ast.Name):
        return annotation.id == "str"
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        return _annotation_is_str_like(annotation.left) or _annotation_is_str_like(annotation.right)
    if isinstance(annotation, ast.Subscript):
        base_name = _annotation_base_name(annotation.value)
        if base_name == "Optional":
            return _annotation_is_str_like(annotation.slice)
        if base_name == "Union":
            elts = annotation.slice.elts if isinstance(annotation.slice, ast.Tuple) else [annotation.slice]
            return any(_annotation_is_str_like(e) for e in elts)
        if base_name == "Annotated":
            sl = annotation.slice
            elts = sl.elts if isinstance(sl, ast.Tuple) else [sl]
            return bool(elts) and _annotation_is_str_like(elts[0])
    return False


# Builtin annotations that, written bare, give a schema `type` that excludes
# null. Deliberately a closed list: a repo-defined alias or class could be
# anything (including `X | None` behind a name), so it's never flagged.
_NON_NULLABLE_BUILTINS = {"str", "int", "float", "bool", "list", "dict", "tuple", "set", "bytes"}
# typing's capitalized aliases of the same containers (`Dict[str, Any]`), which
# are just as non-nullable and still common in older FastMCP code.
_NON_NULLABLE_TYPING = {"List", "Dict", "Tuple", "Set", "FrozenSet", "Sequence", "Mapping"}
# Classes defined in the scanned repo that reject None: pydantic models, enums,
# TypedDicts and dataclasses (`dateParam: DateParam = None`). Filled per scan by
# analyze_repo; a model imported from a library stays unknown, so not flagged.
_MODEL_CLASSES: set[str] = set()
_MODEL_BASES = {"BaseModel", "Enum", "StrEnum", "IntEnum", "Flag", "IntFlag", "TypedDict"}


def _collect_model_classes(trees: list[tuple[str, "ast.Module"]]) -> set[str]:
    """Names of repo classes pydantic validates as non-nullable. A subclass of
    a repo model counts too (found by repeating until nothing new is added).
    RootModel is left out (`RootModel[X | None]` accepts None), and so is any
    name that's also bound by an assignment somewhere, since that alias could
    make it nullable."""
    classes: list[ast.ClassDef] = []
    assigned: set[str] = set()
    for _, tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                classes.append(node)
            elif isinstance(node, ast.Assign):
                assigned.update(t.id for t in node.targets if isinstance(t, ast.Name))
            elif isinstance(node, ast.AnnAssign) and node.value is not None and isinstance(node.target, ast.Name):
                assigned.add(node.target.id)
            elif type(node).__name__ == "TypeAlias" and isinstance(node.name, ast.Name):
                assigned.add(node.name.id)

    def base_names(c: ast.ClassDef) -> set[str]:
        return {_annotation_base_name(b.value if isinstance(b, ast.Subscript) else b) for b in c.bases}

    names: set[str] = set()
    for c in classes:
        if any(_annotation_base_name(d.func if isinstance(d, ast.Call) else d) == "dataclass" for d in c.decorator_list):
            names.add(c.name)
    while True:
        new = {
            c.name for c in classes
            if c.name not in names and "RootModel" not in base_names(c)
            and base_names(c) & (_MODEL_BASES | names)
        }
        if not new:
            break
        names |= new
    return names - assigned


def _is_none_default(default: ast.expr | None) -> bool:
    """`= None`, or `= Field(None, ...)` / `= Field(default=None, ...)`."""
    if isinstance(default, ast.Constant) and default.value is None:
        return True
    if isinstance(default, ast.Call) and _annotation_base_name(default.func) == "Field":
        if default.args and isinstance(default.args[0], ast.Constant) and default.args[0].value is None:
            return True
        return any(
            kw.arg == "default" and isinstance(kw.value, ast.Constant) and kw.value.value is None
            for kw in default.keywords
        )
    return False


def _annotation_rejects_none(annotation: ast.expr | None) -> bool:
    """True only when the annotation is provably non-nullable: a bare builtin
    (`str`, `int`, ...), a parameterized builtin container (`list[str]`), or
    `Annotated[<one of those>, ...]`. Anything that mentions None/Optional/
    Union/Any, or any name this module can't see the definition of, is
    treated as nullable so the check can't false-positive on it."""
    if isinstance(annotation, ast.Name):
        return (
            annotation.id in _NON_NULLABLE_BUILTINS or annotation.id in _NON_NULLABLE_TYPING
            or annotation.id in _MODEL_CLASSES
        )
    if isinstance(annotation, ast.Subscript):
        base_name = _annotation_base_name(annotation.value)
        if base_name == "Annotated":
            sl = annotation.slice
            elts = sl.elts if isinstance(sl, ast.Tuple) else [sl]
            return bool(elts) and _annotation_rejects_none(elts[0])
        if base_name in _NON_NULLABLE_TYPING:
            return True  # `Dict[...]` or `typing.Dict[...]`
        return isinstance(annotation.value, ast.Name) and base_name in _NON_NULLABLE_BUILTINS
    return False


def _dict_has_str_key(d: ast.Dict, key: str) -> bool:
    return any(isinstance(k, ast.Constant) and k.value == key for k in d.keys)


def _field_call_has_format_hint(node: ast.expr) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else None)
    if name != "Field":
        return False
    if _kwarg_present(node, "format"):
        return True
    extra = _kwarg_call(node, "json_schema_extra")
    # json_schema_extra is normally a dict literal (`{"format": "uri"}`), not
    # a call — _kwarg_call only matches ast.Call, so fetch it separately here
    # rather than reusing that helper for a shape it wasn't built for.
    for kw in node.keywords:
        if kw.arg == "json_schema_extra" and isinstance(kw.value, ast.Dict):
            if _dict_has_str_key(kw.value, "format"):
                return True
    return False


def _param_has_url_format_hint(arg: ast.arg, default: ast.expr | None) -> bool:
    """Whether a URL-shaped parameter declares a `format` schema hint —
    `Annotated[str, Field(format="uri")]`, `Field(json_schema_extra={"format": "uri"})`,
    or the `x: str = Field(...)` default-value spelling of either. Doesn't
    resolve a shared type-alias the way `_param_documented_via_field` does for
    descriptions — a repo-wide `UrlField = Annotated[str, Field(format="uri")]`
    alias would currently still be flagged. Known limitation, not a silent gap."""
    annotation = arg.annotation
    if isinstance(annotation, ast.Subscript):
        base = annotation.value
        base_name = base.attr if isinstance(base, ast.Attribute) else (base.id if isinstance(base, ast.Name) else None)
        if base_name == "Annotated":
            sl = annotation.slice
            elts = sl.elts if isinstance(sl, ast.Tuple) else [sl]
            if any(_field_call_has_format_hint(e) for e in elts[1:]):
                return True
    return _field_call_has_format_hint(default) if default is not None else False


def _collect_field_aliases(tree: ast.Module, registry: dict[str, bool]) -> None:
    """Find module-level `Name = Annotated[T, Field(description=...)]` assignments
    so parameters annotated with the alias elsewhere (even in another file) are
    recognized as documented."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = node.value
            if value is None:
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            if not names:
                continue
            documented = False
            if isinstance(value, ast.Subscript):
                base = value.value
                base_name = base.attr if isinstance(base, ast.Attribute) else (base.id if isinstance(base, ast.Name) else None)
                if base_name == "Annotated":
                    sl = value.slice
                    elts = sl.elts if isinstance(sl, ast.Tuple) else [sl]
                    documented = _annotated_elts_have_description(elts, registry)
            elif _field_call_has_description(value):
                documented = True
            if documented:
                for n in names:
                    registry[n] = True


def _build_mount_namespace_map(trees: list[tuple[str, ast.Module]]) -> dict[str, str]:
    """Repo-wide map of file -> namespace prefix, for FastMCP's `main.mount(sub,
    namespace="ns")` pattern (a documented way to compose several sub-servers
    into one — e.g. mcp-atlassian mounts separate jira/confluence FastMCP
    instances this way). Mounting with a namespace renames every tool on the
    mounted server to `ns_toolname` at the protocol level, so two same-named
    tools defined in two mounted sub-servers (e.g. both define `search`) are
    NOT actually duplicates — they're `jira_search`/`confluence_search` to a
    real client. Without this, the tool_name uniqueness check produces a false
    positive on a repo doing nothing wrong.

    Resolution is name-based only, same simplification as the alias/error-
    handling registries above: the mount call's target must be a simple name
    (`X.mount(sub_mcp, namespace=...)`, not an inline expression), and that
    name must be assigned via exactly one `name = SomeCall(...)` across the
    whole repo — ambiguous or unresolvable cases are dropped rather than
    guessed, consistent with this file's existing "don't guess" standard."""
    mount_targets: list[tuple[str, str]] = []
    for _, tree in trees:
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "mount"):
                continue
            if not node.args or not isinstance(node.args[0], ast.Name):
                continue
            namespace = _kwarg_str(node, "namespace") or _kwarg_str(node, "prefix")
            if namespace:
                mount_targets.append((node.args[0].id, namespace))

    if not mount_targets:
        return {}

    var_files: dict[str, set[str]] = {}
    for rel, tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        var_files.setdefault(tgt.id, set()).add(rel)

    result: dict[str, str] = {}
    ambiguous_files: set[str] = set()
    for var_name, namespace in mount_targets:
        files = var_files.get(var_name)
        if not files or len(files) != 1:
            continue
        (owning_file,) = files
        if owning_file in result and result[owning_file] != namespace:
            ambiguous_files.add(owning_file)
            continue
        result[owning_file] = namespace
    for f in ambiguous_files:
        result.pop(f, None)
    return result


_SERVER_START_METHODS = {"run", "serve", "stdio"}


def _if_branch_paths(tree: ast.Module) -> dict[int, tuple[tuple[int, str], ...]]:
    """Line -> the `if` arms enclosing it, outermost first, as (if-node id, "body"/"orelse").

    Two registrations of one name in opposite arms of the same `if` never both run:
    awslabs/cli-agent-orchestrator registers `handoff` under `if ENABLE_WORKING_DIRECTORY:`
    and again under `else:`, dealfluence/adeu registers `read_docx` per `sys.platform`.
    Neither is a duplicate within a running server. `elif` is an `If` inside `orelse`."""
    paths: dict[int, tuple[tuple[int, str], ...]] = {}

    def visit(node: ast.AST, path: tuple[tuple[int, str], ...]) -> None:
        line = getattr(node, "lineno", None)
        if line is not None:
            paths.setdefault(line, path)
        if isinstance(node, ast.If):
            visit(node.test, path)
            for child in node.body:
                visit(child, path + ((id(node), "body"),))
            for child in node.orelse:
                visit(child, path + ((id(node), "orelse"),))
            return
        for child in ast.iter_child_nodes(node):
            visit(child, path)

    visit(tree, ())
    return paths


def _mutually_exclusive(a: tuple[tuple[int, str], ...], b: tuple[tuple[int, str], ...]) -> bool:
    for (node_a, arm_a), (node_b, arm_b) in zip(a, b):
        if node_a != node_b:
            return False
        if arm_a != arm_b:
            return True
    return False


def _find_standalone_entrypoint_files(
    trees: list[tuple[str, ast.Module]], mounted_files: set[str]
) -> set[str]:
    """Files with their own `if __name__ == "__main__": x.run()` block on a
    locally-defined instance — a real, independently-runnable server, found
    dogfooding a monorepo (`jingcheng-chen/rhinomcp`) that ships one real
    server plus dozens of scratch/experimental servers under `experiments/`,
    several of which happen to redeclare the same tool name (`create_object`,
    `analyze_objects`, ...) as the real one for local testing. The spec's
    'SHOULD be unique within a server' doesn't apply across two servers that
    can never both be running at once, so tools in these files are excluded
    from the tool-name-uniqueness comparison against every *other* such file
    (each remains its own group; genuine duplicates within one standalone
    file, or within the shared default group, are still caught).

    The `__main__` block may also start the server through a function defined in the same file
    (`if __name__ == "__main__": main()`), found dogfooding `mrexodia/ida-pro-mcp`, whose
    supervisor and worker servers are separate processes that both expose `idb_open`. A file
    whose instance another file imports is never standalone: tools registered on it from other
    modules share its server, so a name declared in both is a real duplicate.

    Conservative like the mount-namespace map above: a file already known to
    be a mount *target* is never treated as standalone, even if it also has
    its own `__main__` guard for standalone testing — evidence it's meant to
    be composed into another server wins over evidence it can run alone."""
    # Instances other files import (`from pkg.server import mcp`) are shared: tools registered on
    # them from elsewhere belong to the same server, so their file is never standalone.
    imported_names: set[tuple[str, str]] = set()
    for _, tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                stem = node.module.rsplit(".", 1)[-1]
                imported_names.update((stem, a.name) for a in node.names)

    result: set[str] = set()
    for rel, tree in trees:
        if rel in mounted_files:
            continue
        stem = Path(rel).stem
        local_call_vars = {
            tgt.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
            for tgt in node.targets
            if isinstance(tgt, ast.Name) and (stem, tgt.id) not in imported_names
        }
        local_funcs = {
            node.name: node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

        def runs_local_server(scope: ast.AST) -> bool:
            return any(
                isinstance(stmt, ast.Call)
                and isinstance(stmt.func, ast.Attribute)
                and stmt.func.attr in _SERVER_START_METHODS
                and isinstance(stmt.func.value, ast.Name)
                and stmt.func.value.id in local_call_vars
                for stmt in ast.walk(scope)
            )

        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.If)
                and isinstance(node.test, ast.Compare)
                and isinstance(node.test.left, ast.Name)
                and node.test.left.id == "__name__"
                and any(
                    isinstance(c, ast.Constant) and c.value == "__main__"
                    for c in node.test.comparators
                )
            ):
                continue
            # `if __name__ == "__main__": main()`, where main() starts the server, is at least as
            # common as calling run() inline (mrexodia/ida-pro-mcp's supervisor, 12k stars).
            called = {
                c.func.id for c in ast.walk(node)
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id in local_funcs
            }
            if runs_local_server(node) or any(runs_local_server(local_funcs[f]) for f in called):
                result.add(rel)
                break
    return result


def _find_decorator_call(dec: ast.expr, names: set[str]) -> ast.Call | None:
    node = dec
    if isinstance(node, ast.Call):
        func = node.func
    else:
        func = node
    attr_name = None
    if isinstance(func, ast.Attribute):
        attr_name = func.attr
    elif isinstance(func, ast.Name):
        attr_name = func.id
    if attr_name in names:
        return node if isinstance(node, ast.Call) else None
    return None


def _kwarg_str(call: ast.Call, key: str) -> str | None:
    for kw in call.keywords:
        if kw.arg == key and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
            return kw.value.value
    return None


def _kwarg_str_list(call: ast.Call, key: str) -> set[str]:
    for kw in call.keywords:
        if kw.arg == key and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
            return {
                elt.value for elt in kw.value.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            }
    return set()


def _kwarg_call(call: ast.Call, key: str) -> ast.Call | None:
    for kw in call.keywords:
        if kw.arg == key and isinstance(kw.value, ast.Call):
            return kw.value
    return None


def _kwarg_bool(call: ast.Call, *keys: str) -> bool | None:
    """Reads a boolean keyword argument, trying each of `keys` in turn — for
    reading either the snake_case or camelCase spelling of the same
    ToolAnnotations field without the caller needing to know which one a
    given SDK version uses."""
    for kw in call.keywords:
        if kw.arg in keys and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, bool):
            return kw.value.value
    return None


def _kwarg_present(call: ast.Call, *keys: str) -> bool:
    """Whether any of `keys` was passed at all, regardless of its value —
    for a field like `destructiveHint` whose *presence* is the thing that
    matters (the spec defines it as meaningful only when `readOnlyHint` is
    false, not any particular value of it)."""
    return any(kw.arg in keys for kw in call.keywords)


def _contains_try_except(node: ast.AST) -> tuple[bool, bool]:
    has_try = False
    has_bare = False
    for n in ast.walk(node):
        if isinstance(n, ast.Try):
            has_try = True
            for handler in n.handlers:
                if handler.type is None:
                    has_bare = True
    return has_try, has_bare


def _direct_call_names(node: ast.AST, import_aliases: dict[str, str] | None = None) -> set[str]:
    """Direct calls inside a node's subtree, by the name they'd be `def`-ed
    under: bare-name calls (`foo(...)`) by their name, and attribute/method
    calls (`self.foo(...)`, `client.request(...)`) by the attribute name —
    a real, common delegation shape (a service/context object's method doing
    the actual work) that's just as legitimate a place for error handling to
    live as a bare function. Bare names are additionally resolved through
    `from x import y as z`-style aliases back to the real function name (e.g.
    `_compare_strategies()` in the caller resolves to `compare_strategies`,
    the name it's actually defined under) so registry lookups keyed by def
    name still hit. Both forms are name-only, not type- or import-resolved —
    a method call is matched against ANY def/method in the repo with that
    name, so a very common method name (`get`, `run`, `close`) can collide
    with an unrelated definition; an accepted risk, the same simplification
    already applied to bare-name collisions across files."""
    names = {
        n.func.id for n in ast.walk(node)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }
    if import_aliases:
        names = {import_aliases.get(n, n) for n in names}
    method_names = {
        n.func.attr for n in ast.walk(node)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
    }
    return names | method_names


def _build_import_aliases(trees: list[tuple[str, ast.Module]]) -> dict[str, str]:
    """Repo-wide map of `from x import y as z` -> {z: y}, so a call site using
    the alias can be resolved back to the name a function is actually
    `def`-ed under. Same name-only simplification as everywhere else here —
    doesn't check that the alias's source module is the one that really
    defines `y`."""
    aliases: dict[str, str] = {}
    for _, tree in trees:
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom):
                for alias in n.names:
                    if alias.asname and alias.asname != alias.name:
                        aliases[alias.asname] = alias.name
    return aliases


def _build_error_handling_registry(
    trees: list[tuple[str, ast.Module]], import_aliases: dict[str, str]
) -> dict[str, bool]:
    """Repo-wide, name-based (not import-resolved — same simplification as the
    Field alias registry) map of function name -> whether it handles errors
    itself or by delegating to another locally-defined function that does,
    transitively. A tool that only calls a helper with its own try/except
    two or three calls deep (a real pattern seen dogfooding — e.g. a tool
    calling a service function that calls a network-request function with
    the actual try/except) shouldn't be flagged as having no error handling.

    Resolution is by function name only, not by which module it's imported
    from, so two same-named functions in different files are not
    distinguished — an accepted risk, consistent with the alias registry."""
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for _, tree in trees:
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions[n.name] = n

    # Bounded breadth-first search per function: handled if it, or anything it
    # reaches within 5 calls, has its own try/except. An earlier memoized
    # recursion cached a provisional False for a function on a call cycle (and
    # results cut short by the depth limit), so the answer depended on which
    # end of the cycle was resolved first: set iteration order, which changes
    # with the hash seed. Found as run-to-run flips on oraios/serena.
    own = {name: _contains_try_except(node)[0] for name, node in functions.items()}
    callees = {name: _direct_call_names(node, import_aliases) for name, node in functions.items()}
    memo: dict[str, bool] = {}
    for name in functions:
        seen, frontier, found = {name}, [name], own[name]
        for _ in range(5):
            if found or not frontier:
                break
            nxt = []
            for fn_name in frontier:
                for callee in callees[fn_name]:
                    if callee in functions and callee not in seen:
                        seen.add(callee)
                        nxt.append(callee)
            found = any(own[c] for c in nxt)
            frontier = nxt
        memo[name] = found
    # A tool calling the alias directly (e.g. `_compare_strategies()` for a
    # function actually `def`-ed as `compare_strategies`) should still hit —
    # make the registry itself alias-aware rather than requiring every call
    # site to resolve through import_aliases too.
    for alias_name, real_name in import_aliases.items():
        if real_name in memo:
            memo.setdefault(alias_name, memo[real_name])
    return memo


# A tool declaring `readOnlyHint: true` is a real, load-bearing signal — an
# agent framework may gate approval prompts or safety checks on it (verified
# real-world case: DeusData/codebase-memory-mcp#2118, where 13 of 15 tools
# were mislabeled destructive/not-read-only, affecting exactly this kind of
# client-side gating). This looks for the opposite, more dangerous
# direction: a tool that claims to be read-only but whose own body contains
# an obvious write/mutation signature. Deliberately narrow and conservative
# — a raw SQL mutation verb, a file opened in a write mode, a filesystem
# deletion call, or a client library's mutating HTTP verb (scoped to a
# recognizable client name, since bare `.post(`/`.delete(` are common method
# names for plenty of non-HTTP things) — not `.save()`/`.commit()` alone,
# which are common enough on read-only code paths (an ORM's read-only
# session, a computed result saved to a local variable) to be more noise
# than signal. A hit here means "worth a human look", not a confirmed bug.
_MUTATION_SIGNALS: list[tuple[re.Pattern, str]] = [
    (re.compile(r'\b(INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|DROP\s+TABLE|ALTER\s+TABLE)\b', re.IGNORECASE), "a raw SQL mutation statement"),
    (re.compile(r'open\([^)]*[\'"](w|a|wb|ab|w\+|a\+)[\'"]'), "a file opened in a write/append mode"),
    (re.compile(r'\b(os\.remove|os\.unlink|os\.rmdir|shutil\.rmtree)\('), "a filesystem deletion call"),
    (re.compile(r'\b(requests|httpx|client|session)\.(put|delete|patch)\('), "a mutating HTTP client call"),
]

# `.post(` is also how plenty of read-only RPCs are called: a search,
# suggestion or query service takes its input as a POST body. Verified FP:
# awslabs/mcp aws-api-mcp-server `suggest_aws_commands` (readOnlyHint true,
# `session.post(ENDPOINT_SUGGEST_AWS_COMMANDS, json={'query': ...})`). A POST
# counts as a mutation signal only when its URL argument doesn't name one of
# those read-style endpoints.
_HTTP_POST_CALL = re.compile(r'\b(requests|httpx|client|session)\.post\(\s*([^,)]*)')
_READ_STYLE_ENDPOINT = re.compile(r'suggest|search|query|lookup', re.IGNORECASE)


def _scan_for_mutation_signal(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    try:
        body_text = ast.unparse(fn)
    except Exception:
        return None
    for pattern, label in _MUTATION_SIGNALS:
        if pattern.search(body_text):
            return label
    for m in _HTTP_POST_CALL.finditer(body_text):
        if not _READ_STYLE_ENDPOINT.search(m.group(2)):
            return "a mutating HTTP client call"
    return None


def _analyze_function_as_tool(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    file: str,
    description_override: str | None = None,
    alias_registry: dict[str, bool] | None = None,
    name_override: str | None = None,
    excluded_arg_names: set[str] | None = None,
    error_handling_registry: dict[str, bool] | None = None,
    declared_read_only: bool | None = None,
    declared_destructive_true: bool = False,
    plain_string_ok: bool = True,
) -> ToolFinding:
    tool_name = name_override or fn.name
    docstring = ast.get_docstring(fn)
    description = (
        description_override if description_override is not None
        else (docstring.splitlines()[0].strip() if docstring else "")
    )
    all_args = fn.args.args
    excluded = excluded_arg_names or set()
    # FastMCP's `exclude_args=[...]` removes a param from the exposed tool
    # schema entirely — an agent can never pass it, so it isn't part of what
    # needs documenting, typing, or counting as a schema parameter at all.
    # A `Context`-typed parameter gets the same treatment automatically,
    # without needing exclude_args: FastMCP injects it at call time and
    # strips it from the schema before the schema is ever built (verified
    # against fastmcp's own function_parsing.py, without_injected_parameters).
    args = [
        a for a in all_args
        if a.arg not in ("self", "cls") and a.arg not in excluded and not _is_context_param(a)
    ]
    typed = sum(1 for a in args if a.annotation is not None)
    doc_params = (
        _get_docstring_sections(docstring)
        | _get_sphinx_documented_params(docstring)
        | _get_numpy_documented_params(docstring)
    )

    defaults_by_arg = dict(zip(all_args[len(all_args) - len(fn.args.defaults):], fn.args.defaults))
    field_documented_names = {
        a.arg for a in args
        if _param_documented_via_field(a, defaults_by_arg.get(a), alias_registry, plain_string_ok)
    }
    documented_count = len(doc_params | field_documented_names)

    has_try, has_bare = _contains_try_except(fn)
    if not has_try and error_handling_registry:
        # No try/except in this function's own body, but it may delegate its
        # real work to a locally-defined helper (possibly several calls deep)
        # that already handles errors — see _build_error_handling_registry.
        has_try = any(
            error_handling_registry.get(callee, False) for callee in _direct_call_names(fn)
        )
        # ...or be wrapped by a locally-defined decorator that does, e.g.
        # tskovlund/mcp-score's `@score_tool`, which turns BridgeError into an
        # actionable ToolError around every tool.
        if not has_try:
            has_try = any(
                error_handling_registry.get(_annotation_base_name(
                    d.func if isinstance(d, ast.Call) else d) or "", False)
                for d in fn.decorator_list
            )

    finding = ToolFinding(
        name=tool_name,
        file=file,
        line=fn.lineno,
        has_description=bool(description.strip()),
        description_len=len(description.strip()),
        description_display_width=description_display_width(description.strip()),
        param_count=len(args),
        typed_param_count=typed,
        has_docstring_params=documented_count >= len(args) and len(args) > 0,
        has_try_except=has_try,
        has_bare_except=has_bare,
        description_text=description,
        param_names=[a.arg for a in args],
        required_param_names=[a.arg for a in args if a not in defaults_by_arg],
        param_types={a.arg: ast.unparse(a.annotation) for a in args if a.annotation is not None},
    )

    if not finding.has_description:
        finding.issues.append(ToolIssue(
            tool_name, file, fn.lineno, "description",
            "Tool has no description. An agent cannot decide when to call this.",
            "error",
        ))
    elif finding.description_display_width < 10:
        finding.issues.append(ToolIssue(
            tool_name, file, fn.lineno, "description",
            f"Description is only {finding.description_len} chars — likely just restates the name.",
            "warning",
        ))

    if args and typed < len(args):
        finding.issues.append(ToolIssue(
            tool_name, file, fn.lineno, "types",
            f"{len(args) - typed}/{len(args)} parameters have no type annotation.",
            "warning",
        ))

    if args and not finding.has_docstring_params:
        dropped = [] if plain_string_ok else [
            a.arg for a in args if a.arg not in field_documented_names and _has_plain_string_annotated_doc(a)
        ]
        if dropped:
            message = (
                f"Parameter description(s) for {', '.join(dropped)} are written as Annotated[T, \"...\"], "
                "which the official MCP Python SDK drops from the schema (pydantic ignores bare-string "
                "metadata) — the model only sees names, not intent. Use Annotated[T, Field(description=...)] "
                "or an Args: docstring section instead."
            )
        else:
            documented_names = doc_params | field_documented_names
            missing = [a.arg for a in args if a.arg not in documented_names]
            if len(missing) < len(args):
                # Some parameters are documented, so saying "no Args: section"
                # would be wrong: name the ones that aren't.
                message = (
                    f"{len(missing)} of {len(args)} parameters aren't documented: {', '.join(missing)} — "
                    "the model only sees their names, not intent. Add them to the docstring's "
                    "Args:/:param: section or give each a Field(description=...)."
                )
            else:
                message = (
                    "Parameters aren't documented — no Args:/:param: docstring section and no per-parameter "
                    "Field(description=...) — the model only sees names, not intent."
                )
        finding.issues.append(ToolIssue(tool_name, file, fn.lineno, "param_docs", message, "warning"))

    url_params_missing_format = [
        a.arg for a in args
        if _is_url_param_name(a.arg)
        and _annotation_is_str_like(a.annotation)
        and not _param_has_url_format_hint(a, defaults_by_arg.get(a))
    ]
    if url_params_missing_format:
        finding.issues.append(ToolIssue(
            tool_name, file, fn.lineno, "url_format_hint",
            f"{', '.join(url_params_missing_format)} looks like a URL parameter (by name) but "
            "has no `format: \"uri\"` schema hint — a schema-only client (a fuzzer, or a strict "
            "schema-driven agent) sees a bare string, not a URL. Add it via "
            "`Field(json_schema_extra={\"format\": \"uri\"})`. Name-based heuristic — worth a "
            "human look, not confirmed.",
            "warning",
        ))

    none_default_mismatch = [
        a.arg for a in args
        if _is_none_default(defaults_by_arg.get(a)) and _annotation_rejects_none(a.annotation)
    ]
    if none_default_mismatch:
        finding.issues.append(ToolIssue(
            tool_name, file, fn.lineno, "none_default_type",
            f"{', '.join(none_default_mismatch)} defaults to None but is typed as a non-optional "
            "type, so the schema advertises `\"default\": null` on a field whose `type` excludes "
            "null — a client that sends that advertised default explicitly (some agent frameworks "
            "fill every optional field with null) gets a validation error instead of the default. "
            "Annotate it as `T | None` (or `Optional[T]`).",
            "warning",
        ))

    if not has_try:
        finding.issues.append(ToolIssue(
            tool_name, file, fn.lineno, "error_handling",
            "No try/except in this function's own body. FastMCP still catches an unhandled "
            "exception here and returns a structured error rather than a raw traceback, but "
            "the model only sees the generic exception text — a tool-level catch that raises "
            "a specific, actionable message gives the model something it can act on. (Delegation "
            "to a locally-defined Python helper with its own try/except is already resolved "
            "before this warning fires; a helper outside this repo, or a TS/JS helper, isn't — "
            "see Known Limitations.)",
            "warning",
        ))
    if has_bare:
        finding.issues.append(ToolIssue(
            tool_name, file, fn.lineno, "bare_except",
            "Bare 'except:' swallows all errors including cancellation — catch specific exceptions.",
            "error",
        ))
    stdout_line = _stdout_write_line(fn)
    if stdout_line is not None:
        # Kept only when the repo runs over stdio (see analyze_repo); harmless over HTTP.
        finding.issues.append(ToolIssue(
            tool_name, file, stdout_line, "stdout_write",
            "Writes to stdout (print() without file=, or sys.stdout.write) inside the tool. Over "
            "stdio, stdout is the JSON-RPC stream and the spec says a server MUST NOT write "
            "anything there that isn't an MCP message. Python buffers stdout on a pipe, so the text "
            "goes out in ~8 KB bursts, and a burst that ends mid-line gets glued to the front of the "
            "next JSON-RPC response; the official Python SDK client then drops that response and "
            "the call times out (measured: 1 of 200 calls). "
            "Send it to stderr (print(..., file=sys.stderr)) or use logging / ctx.info().",
            "warning",
        ))

    if declared_read_only:
        mutation_signal = _scan_for_mutation_signal(fn)
        if mutation_signal:
            finding.issues.append(ToolIssue(
                tool_name, file, fn.lineno, "annotation_mismatch",
                f"Declared readOnlyHint: true, but this tool's own body contains {mutation_signal} — "
                "an agent framework that gates approval prompts on this hint may skip confirming an "
                "action that isn't actually read-only. Heuristic — worth a human look, not confirmed.",
                "warning", "security",
            ))
        if declared_destructive_true:
            finding.issues.append(ToolIssue(
                tool_name, file, fn.lineno, "annotation_contradiction",
                "Declared readOnlyHint: true and destructiveHint: true — the spec defines "
                "destructiveHint as meaningful only when readOnlyHint is false, so this combination "
                "is self-contradictory. Common when a new tool is cloned from an existing "
                "write-tool's annotation block and only readOnlyHint gets flipped to true, leaving "
                "destructiveHint: true behind.",
                "warning", "security",
            ))

    return finding


def _is_tool_registration_call(node: ast.AST) -> bool:
    """`<x>.tool(...)`, e.g. `mcp.tool(meta=...)`."""
    return (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr in FASTMCP_DECORATOR_NAMES
    )


def _collect_tool_decorator_names(trees: list[tuple[str, ast.Module]]) -> set[str]:
    """Names of a repo's own decorators that register a tool through
    `mcp.tool`, so `@td_tool(scope=...)` counts like `@mcp.tool(...)`.
    Two shapes, both from the 2026-10 census:
    - a factory that returns `mcp.tool(...)` (twelvedata/mcp's
      `td_tool`, 27 tools), or returns another such factory's call
      (its `_local_only_tool` -> `td_tool(**kwargs)`);
    - a decorator named like a tool that adds the function to a
      module-level collection, in a module that also calls `.tool(` to
      register that collection (panther-labs/mcp-panther's `mcp_tool`
      plus `register_all_tools`, 36 tools).
    Name-based like every other registry here."""
    names: set[str] = set()
    top_level = [
        (tree, n) for _, tree in trees for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    read_registries: set[str] | None = None  # computed once: a per-function rescan was quadratic (aming-claw, 691 files)
    for tree, fn in top_level:
        if "tool" not in fn.name.lower():
            continue
        module_names = {
            t.id for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign))
            for t in (n.targets if isinstance(n, ast.Assign) else [n.target]) if isinstance(t, ast.Name)
        }
        adds_to_registry = any(
            isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr in ("add", "append") and isinstance(n.func.value, ast.Name)
            and n.func.value.id in module_names
            for n in ast.walk(fn)
        )
        if adds_to_registry and any(_is_tool_registration_call(n) for n in ast.walk(tree)):
            names.add(fn.name)
        # chunkhound/chunkhound's `@register_tool(description=..., name=...)`:
        # the inner decorator stores `TOOL_REGISTRY[name] = Tool(...)` in a
        # module-level dict that a low-level `list_tools` handler reads
        # (`TOOL_REGISTRY.items()`), no `.tool(` anywhere (0 of 5 found before).
        # Only the decorator-factory shape: the store happens in a nested
        # function that the factory returns. A plain function that writes a
        # dict (mcp-codebase-index's low-level `call_tool` handler) isn't one.
        nested = {n.name: n for n in fn.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        returned = [nested[r.value.id] for r in fn.body
                    if isinstance(r, ast.Return) and isinstance(r.value, ast.Name) and r.value.id in nested]
        stored = {
            t.value.id for inner in returned for n in ast.walk(inner) if isinstance(n, ast.Assign)
            for t in n.targets if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name)
            and t.value.id in module_names
        }
        if stored:
            if read_registries is None:
                read_registries = _registry_reads(trees)
            if stored & read_registries:
                names.add(fn.name)
    # Methods of a registry class count too: haris-musa/excel-mcp-server's
    # `@tools.reader("Read range")`, where `reader` returns
    # `self._register(...)` and that returns a nested `decorate(fn)` that
    # calls `self.server.tool(...)(fn)` (26 tools, 0 found before).
    methods = [
        n for _, tree in trees for cls in ast.walk(tree) if isinstance(cls, ast.ClassDef)
        for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    # A factory can live inside the function that builds the server, closing
    # over it: retentioneering's `def _tool(): def decorator(fn): ...
    # return mcp.tool()(wrapper)` inside `build_server()` (12 tools, scanned
    # as one tool named `wrapper` before).
    nested_defs = [
        n for _, top in top_level for n in ast.walk(top)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n is not top
    ]
    candidates = [fn for _, fn in top_level] + methods + nested_defs
    for fn in candidates:
        if fn.name not in FASTMCP_DECORATOR_NAMES and _returns_registering_closure(fn):
            names.add(fn.name)
    changed = True
    while changed:
        changed = False
        for fn in candidates:
            if fn.name in names or fn.name in FASTMCP_DECORATOR_NAMES:
                continue
            for n in ast.walk(fn):
                if not (isinstance(n, ast.Return) and isinstance(n.value, ast.Call)):
                    continue
                callee = n.value.func
                if (
                    _is_tool_registration_call(n.value)
                    or (isinstance(callee, ast.Name) and callee.id in names)
                    or (isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name)
                        and callee.value.id == "self" and callee.attr in names)
                ):
                    names.add(fn.name)
                    changed = True
                    break
    return names


def _registry_reads(trees: list[tuple[str, ast.Module]]) -> set[str]:
    """Names read as a registry anywhere in the repo: `REG.items()` /
    `.values()` / `.keys()`, or `for x in REG`."""
    out: set[str] = set()
    for _, tree in trees:
        for n in ast.walk(tree):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("items", "values", "keys")
                    and isinstance(n.func.value, ast.Name)):
                out.add(n.func.value.id)
            elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)) and isinstance(n.iter, ast.Name):
                out.add(n.iter.id)
    return out


def _module_str_constant(tree: ast.Module, name: str) -> str | None:
    """`NAME = "..."` (or a triple-quoted string) at module level, exactly once."""
    found = [
        n.value.value for n in tree.body
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
        and n.targets[0].id == name and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
    ]
    return found[0] if len(found) == 1 else None


def _returns_registering_closure(fn: FuncDef) -> bool:
    """`fn` returns a function it defines that registers a tool, the usual
    decorator-factory shape: `def decorate(f): server.tool(...)(f); return f`
    then `return decorate`."""
    nested = {n.name: n for n in fn.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    return any(
        isinstance(r, ast.Return) and isinstance(r.value, ast.Name) and r.value.id in nested
        and any(_is_tool_registration_call(c) for c in ast.walk(nested[r.value.id]))
        for r in fn.body
    )


# Agent frameworks whose own bare `@tool` builds a tool for that framework,
# not an MCP server: a LangChain `@tool` in opena2a-org/agent-identity-management's
# examples and a CrewAI `@tool("...")` in ababdotai/awesome-agent-quickstart were
# graded as MCP tools (2026-10-18 grade check). FastMCP 3's standalone
# `from fastmcp.tools import tool` still counts.
_NON_MCP_TOOL_MODULES = (
    "langchain", "langchain_core", "langchain_community", "langgraph", "crewai", "crewai_tools",
    "smolagents", "strands", "llama_index", "pydantic_ai", "autogen", "autogen_core",
    "google.adk", "haystack", "agents", "agno", "phi",
)


def _foreign_tool_names(tree: ast.Module, local_modules: frozenset[str] = frozenset()) -> set[str]:
    """Local names bound to a non-MCP framework's `tool` decorator, including a
    repo's own non-MCP `tool` (see `_local_non_mcp_tool_modules`)."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            if (any(node.module == m or node.module.startswith(m + ".") for m in _NON_MCP_TOOL_MODULES)
                    or _matches_local_module(node.module, local_modules)):
                names.update(a.asname or a.name for a in node.names if a.name == "tool")
    return names


def _module_name(rel: str) -> str:
    """Dotted module path for a repo file: `src/gaia/__init__.py` -> `src.gaia`."""
    dotted = rel[:-3].replace("/", ".")
    return dotted[: -len(".__init__")] if dotted.endswith(".__init__") else dotted


def _matches_local_module(module: str, local_modules: frozenset[str]) -> bool:
    """An absolute import names a repo file if the file's dotted path ends with
    it (`gaia.agents.base.tools` matches `src/gaia/agents/base/tools.py`)."""
    return any(m == module or m.endswith("." + module) for m in local_modules)


def _local_non_mcp_tool_modules(trees: list[tuple[str, ast.Module]]) -> frozenset[str]:
    """Repo modules whose `tool` is the repo's own decorator, not MCP's: the file
    defines a top-level `def tool` that never calls `.tool(` / `.add_tool(` and
    imports neither mcp nor fastmcp. Modules that re-export such a `tool`
    (`from gaia.agents.base.tools import tool` in `gaia/__init__.py`) count too.
    amd/gaia's `@tool(atomic=True)` fills an internal registry; its tools reach
    MCP through a bridge that builds its own schema, so mcp-doctor's FastMCP
    checks (null defaults) don't apply to them (bug #141)."""
    mcp_files = [tree for _, tree in trees if _imports_fastmcp(tree) or _imports_mcp(tree)]
    modules = set()
    for rel, tree in trees:
        defs = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "tool"]
        if not defs or _imports_fastmcp(tree) or _imports_mcp(tree):
            continue
        registers = any(
            isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr in ("tool", "add_tool")
            for d in defs for c in ast.walk(d)
        )
        if registers:
            continue
        # The registry the decorator fills must not feed an MCP server either:
        # alpha_vantage_mcp's `@tool` appends to `_all_tools_registry`, which its
        # MCP server imports and passes, function by function, to `mcp.tool()`.
        mod = _module_name(rel)
        registry = _names_written_by(defs)
        if registry and any(_imports_name_from(t, mod, registry) for t in mcp_files):
            continue
        modules.add(mod)
    changed = True
    while changed:
        changed = False
        for rel, tree in trees:
            mod = _module_name(rel)
            if mod in modules:
                continue
            for node in tree.body:
                if (isinstance(node, ast.ImportFrom) and node.module and node.level == 0
                        and any(a.name == "tool" for a in node.names)
                        and _matches_local_module(node.module, frozenset(modules))):
                    modules.add(mod)
                    changed = True
                    break
    return frozenset(modules)


def _names_written_by(defs: list[ast.AST]) -> set[str]:
    """Module-level names a decorator mutates: `REG.append(f)`, `REG[name] = f`."""
    names = set()
    for d in defs:
        for n in ast.walk(d):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr in ("append", "add", "update", "setdefault", "extend")
                    and isinstance(n.func.value, ast.Name)):
                names.add(n.func.value.id)
            elif isinstance(n, (ast.Assign, ast.AugAssign)):
                for t in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                    if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name):
                        names.add(t.value.id)
    return names


def _imports_name_from(tree: ast.Module, module: str, names: set[str]) -> bool:
    """Whether a file imports any of `names` from the repo module `module`."""
    for node in ast.walk(tree):
        if (isinstance(node, ast.ImportFrom) and node.module and node.level == 0
                and _matches_local_module(node.module, frozenset({module}))
                and any(a.name in names for a in node.names)):
            return True
    return False


def _imports_mcp(tree: ast.Module) -> bool:
    """Whether a file imports the official `mcp` package at all."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and not node.level:
            if node.module == "mcp" or node.module.startswith("mcp."):
                return True
        elif isinstance(node, ast.Import) and any(a.name.split(".")[0] == "mcp" for a in node.names):
            return True
    return False


def _disables_tool(node: ast.AST) -> bool:
    """A dict literal with `"enabled": False` anywhere inside (a conditional like
    `{} if V3 else {"enabled": False}` counts: on v3 the same tools are hidden by
    a later call instead)."""
    for d in ast.walk(node):
        if isinstance(d, ast.Dict):
            for k, v in zip(d.keys, d.values):
                if (isinstance(k, ast.Constant) and k.value == "enabled"
                        and isinstance(v, ast.Constant) and v.value is False):
                    return True
    return False


def _collect_disabled_kwargs(trees: list[tuple[str, ast.Module]]) -> set[str]:
    """Module-level names bound to tool kwargs that hide the tool, splatted as
    `@mcp.tool(**DISABLED_TOOL_KWARGS)` (manykarim/rf-mcp: 12 tools registered
    but filtered from tools/list)."""
    names: set[str] = set()
    for _, tree in trees:
        for node in tree.body:
            target = node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else (
                node.target if isinstance(node, ast.AnnAssign) and node.value is not None else None)
            if isinstance(target, ast.Name) and _disables_tool(node.value):
                names.add(target.id)
    return names


def _decorator_disables(call: ast.Call, disabled_kwargs: set[str]) -> bool:
    """`@mcp.tool(enabled=False)` or `@mcp.tool(**NAME)` with NAME hiding the tool:
    registered, but never listed to an agent."""
    for kw in call.keywords:
        if kw.arg == "enabled" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
            return True
        if kw.arg is None and isinstance(kw.value, ast.Name) and kw.value.id in disabled_kwargs:
            return True
    return False


def _find_fastmcp_tools(
    tree: ast.Module,
    file: str,
    alias_registry: dict[str, bool] | None = None,
    error_handling_registry: dict[str, bool] | None = None,
    plain_string_ok: bool = True,
    decorator_names: set[str] = FASTMCP_DECORATOR_NAMES,
    disabled_kwargs: set[str] = frozenset(),
    local_non_mcp_tool_modules: frozenset[str] = frozenset(),
) -> list[ToolFinding]:
    findings = []
    foreign = _foreign_tool_names(tree, local_non_mcp_tool_modules)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            func = dec.func if isinstance(dec, ast.Call) else dec
            if isinstance(func, ast.Name) and func.id in foreign:
                continue
            call = _find_decorator_call(dec, decorator_names)
            if call is None:
                # bare @mcp.tool with no parens still counts
                attr = dec.attr if isinstance(dec, ast.Attribute) else (dec.id if isinstance(dec, ast.Name) else None)
                if attr not in decorator_names:
                    continue
                findings.append(_analyze_function_as_tool(
                    node, file, alias_registry=alias_registry, error_handling_registry=error_handling_registry,
                    plain_string_ok=plain_string_ok,
                ))
                break
            if _decorator_disables(call, disabled_kwargs):
                break
            description_override = _kwarg_str(call, "description")
            if description_override is None:
                desc_kw = next((kw.value for kw in call.keywords if kw.arg == "description"), None)
                if isinstance(desc_kw, ast.Name):
                    description_override = _module_str_constant(tree, desc_kw.id)
            name_override = _kwarg_str(call, "name")
            excluded_args = _kwarg_str_list(call, "exclude_args")
            annotations_call = _kwarg_call(call, "annotations")
            declared_read_only = (
                _kwarg_bool(annotations_call, "read_only_hint", "readOnlyHint")
                if annotations_call is not None else None
            )
            # Only an explicit `true` contradicts readOnlyHint: an explicit
            # `false` agrees with it (careful code sets all four hints), so
            # flagging it was noise (yfinance-mcp, pfsense-mcp-server).
            declared_destructive_true = (
                _kwarg_bool(annotations_call, "destructive_hint", "destructiveHint") is True
                if annotations_call is not None else False
            )
            findings.append(_analyze_function_as_tool(
                node, file, description_override, alias_registry, name_override,
                excluded_args, error_handling_registry, declared_read_only,
                declared_destructive_true, plain_string_ok,
            ))
            break
    return findings


def _bare_direct_call_finding(name: str, description: str, file: str, line: int) -> ToolFinding:
    """A ToolFinding for a `.tool(func, name=..., ...)` direct call whose
    `func` couldn't be traced back to a real function definition (see
    `_resolve_direct_call_function`) — only name/description are checked,
    same partial-coverage stance used elsewhere in this codebase when no
    handler is available to inspect. `has_try_except=True` here means "not
    inspected", not "verified present" — the point is to avoid a false
    negative on an axis we genuinely can't check, not to claim it's fine."""
    finding = ToolFinding(
        name=name,
        file=file,
        line=line,
        has_description=bool(description.strip()),
        description_len=len(description.strip()),
        description_display_width=description_display_width(description.strip()),
        param_count=0,
        typed_param_count=0,
        has_docstring_params=False,
        has_try_except=True,
        has_bare_except=False,
        description_text=description,
    )
    if not finding.has_description:
        finding.issues.append(ToolIssue(
            name, file, line, "description",
            "Tool has no description. An agent cannot decide when to call this.",
            "error",
        ))
    elif finding.description_display_width < 10:
        finding.issues.append(ToolIssue(
            name, file, line, "description",
            f"Description is only {finding.description_len} chars — likely just restates the name.",
            "warning",
        ))
    return finding


def _resolve_direct_call_function(
    name: str, scope: ast.AST
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """Resolves `name` to a function definition within `scope`, only when it
    unambiguously refers to one: either `name` is itself a function def
    somewhere in scope, or there is exactly one simple `name = other_name`
    assignment in scope and `other_name` is a function def. Any additional
    assignment to `name` (e.g. `name = wrap_something(name)`, a common way
    to conditionally post-process a tool function before registering it —
    verified against `qdrant/mcp-server-qdrant`) makes which function
    actually gets registered depend on runtime config; correctly left
    unresolved rather than guessing which branch runs."""
    local_funcs = {
        n.name: n for n in ast.walk(scope)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n is not scope
    }
    if name in local_funcs:
        return local_funcs[name]
    assigns = [
        n for n in ast.walk(scope)
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == name for t in n.targets)
    ]
    if len(assigns) != 1:
        return None
    value = assigns[0].value
    if isinstance(value, ast.Name):
        return local_funcs.get(value.id)
    return None


def _enclosing_scope(tree: ast.Module, node: ast.AST) -> ast.AST:
    """Best-effort nearest enclosing function containing `node` (or the
    module itself), found via line-range containment — `ast` doesn't wire up
    parent pointers on its own."""
    best = tree
    for n in ast.walk(tree):
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        end = getattr(n, "end_lineno", None) or n.lineno
        if n.lineno <= node.lineno <= end and (best is tree or n.lineno > best.lineno):
            best = n
    return best


FuncDef = Union[ast.FunctionDef, ast.AsyncFunctionDef]


def _stdout_write_line(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> int | None:
    """Line of the first stdout write in a tool's own body: `print(...)` with no
    `file=` (or `file=sys.stdout`), or `sys.stdout.write(...)`. Helpers it calls
    aren't followed, same as error_handling's own-body rule."""
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if isinstance(f, ast.Name) and f.id == "print":
            target = next((k.value for k in node.keywords if k.arg == "file"), None)
            if target is None or (
                isinstance(target, ast.Attribute) and target.attr == "stdout"
                and isinstance(target.value, ast.Name) and target.value.id == "sys"
            ):
                return node.lineno
        if (isinstance(f, ast.Attribute) and f.attr == "write" and isinstance(f.value, ast.Attribute)
                and f.value.attr == "stdout" and isinstance(f.value.value, ast.Name) and f.value.value.id == "sys"):
            return node.lineno
    return None


def _runs_over_stdio(trees: list[tuple[str, ast.Module]]) -> bool:
    """Evidence a Python server in this repo serves over stdio: `X.run()` with no
    transport (FastMCP's default is stdio), a `"stdio"` literal among `run()`'s
    arguments (`transport=os.getenv("TRANSPORT", "stdio")` counts), `run_stdio_async()`,
    or the low-level SDK's `stdio_server()`. A transport read from argparse counts
    when `stdio` is among its `choices` or its `default` (bug #142:
    `mcp.run(transport=args.transport)` with `default="stdio"` gave no stdio
    evidence, so the repo's stdout findings were all dropped)."""
    for _, tree in trees:
        argparse_values = None
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else None
            if name in ("run_stdio_async", "stdio_server"):
                return True
            if name == "run" and isinstance(f, ast.Attribute):
                if isinstance(f.value, ast.Name) and f.value.id == "uvicorn":
                    continue
                if not node.args and not node.keywords:
                    return True
                args = [*node.args, *(k.value for k in node.keywords)]
                if any(isinstance(c, ast.Constant) and c.value == "stdio" for a in args for c in ast.walk(a)):
                    return True
                if argparse_values is None:
                    argparse_values = _argparse_string_values(tree)
                if any(isinstance(a, ast.Attribute) and "stdio" in argparse_values.get(a.attr, ())
                       for a in args):
                    return True
    return False


_NETWORK_TRANSPORTS = {"sse", "http", "streamable-http", "streamable_http"}


def _runs_over_network_only(tree: ast.Module) -> bool:
    """This file starts its server with an explicit network transport and never
    mentions stdio: `mcp.run(transport="sse")`. Its tools' stdout is harmless even
    when some other file in the repo looks like stdio (Zerone-Laboratories/RIGEL:
    a GLib `loop.run()` elsewhere read as FastMCP's default stdio run).

    Two more shapes count (bug #140): a transport read from argparse, whose
    `choices`/`default` are all network transports (`mcp.run(transport=args.transport)`
    with `choices=["streamable-http", "sse"]`, temporalio/samples-python), and an
    ASGI app served by `uvicorn.run(app, ...)` (Azure-Samples/AI-Gateway's SSE servers)."""
    argparse_values = _argparse_string_values(tree)
    literals = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "run":
            if isinstance(node.func.value, ast.Name) and node.func.value.id == "uvicorn":
                literals.add("http")
                continue
            if not node.args and not node.keywords:
                return False  # FastMCP's bare run() is stdio
            for a in [*node.args, *(k.value for k in node.keywords)]:
                literals.update(c.value for c in ast.walk(a) if isinstance(c, ast.Constant) and isinstance(c.value, str))
                if isinstance(a, ast.Attribute) and a.attr in argparse_values:
                    literals.update(argparse_values[a.attr])
    return bool(literals & _NETWORK_TRANSPORTS) and "stdio" not in literals


def _argparse_string_values(tree: ast.Module) -> dict[str, set[str]]:
    """`add_argument("--transport", choices=[...], default="...")` -> {"transport": {...}}:
    every string a parsed option can take, keyed by its attribute name on the
    parsed namespace. Only options with string `choices` or a string `default`."""
    out: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_argument"):
            continue
        flags = [a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
        dest = _kwarg_str(node, "dest") or next(
            (f.lstrip("-").replace("-", "_") for f in flags if f.startswith("--")), None)
        if dest is None:
            continue
        values = set()
        for kw in node.keywords:
            if kw.arg == "choices" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                values.update(e.value for e in kw.value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str))
            elif kw.arg == "default" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                values.add(kw.value.value)
        if values:
            out[dest] = values
    return out


_AGENT_FRAMEWORKS = ("langchain", "langchain_core", "langgraph", "strands", "pydantic_ai", "crewai",
                     "llama_index", "autogen", "smolagents", "agents")
_EXAMPLE_DIR = re.compile(r"(^|/)(examples?|samples?|docs?|site)/")


def _agent_framework_file(rel: str, tree: ast.Module) -> bool:
    """A file whose `@tool` functions belong to an agent framework, not an MCP server:
    it imports LangChain/Strands/pydantic-ai/... and nothing MCP, or sits under
    examples/ or docs/. Printing there is the agent's own console output, not a
    write into a stdio JSON-RPC stream (found running stdout_write over 427 repos:
    strands-agents/samples, Arize-ai/openinference examples, LangChain tutorials)."""
    if _EXAMPLE_DIR.search(rel):
        return True
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and not node.level:
            roots.add(node.module.split(".")[0])
        elif isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
    return bool(roots & set(_AGENT_FRAMEWORKS)) and not roots & {"mcp", "fastmcp"}


def _imports_fastmcp(tree: ast.Module) -> bool:
    """Whether a file imports FastMCP, standalone or the official SDK's copy."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and not node.level:
            if node.module == "fastmcp" or node.module.startswith(("fastmcp.", "mcp.server.fastmcp", "mcp.server.mcpserver")):
                # mcp.server.mcpserver: the SDK v2 name for FastMCP (MCPServer)
                return True
            if node.module == "mcp.server" and any(a.name in ("FastMCP", "MCPServer") for a in node.names):
                return True
        elif isinstance(node, ast.Import) and any(a.name.split(".")[0] == "fastmcp" for a in node.names):
            return True
    return False


class _RepoFunctions:
    """Repo-wide lookup for a function passed by reference to a registration
    call (`mcp.tool(fn)`, `mcp.add_tool(fn)`), when `fn` is defined in
    another module — e.g. `lens-finance/mcp`, whose `app.py` imports every
    tool from `mcp_server.tools.*` and registers each with `app.add_tool`.
    Only top-level functions of a module, and only a module path that maps
    to exactly one file; anything else stays unresolved."""

    def __init__(self, trees: list[tuple[str, ast.Module]]):
        self.top_level: dict[str, dict[str, FuncDef]] = {}
        self.by_dotted: dict[str, list[str]] = {}
        self.methods: dict[str, list[tuple[FuncDef, str]]] = {}
        self.class_methods: dict[str, list[tuple[dict[str, FuncDef], str]]] = {}
        self.string_tuples: dict[str, dict[str, list[str]]] = {}
        self._bindings: dict[int, dict] = {}
        for rel, tree in trees:
            self.top_level[rel] = {
                n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            self.string_tuples[rel] = _module_string_tuples(tree)
            for cls in ast.walk(tree):
                if isinstance(cls, ast.ClassDef):
                    own = {}
                    for n in cls.body:
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            self.methods.setdefault(n.name, []).append((n, rel))
                            own[n.name] = n
                    self.class_methods.setdefault(cls.name, []).append((own, rel))
            parts = list(Path(rel).with_suffix("").parts)
            if parts and parts[-1] == "__init__":
                parts = parts[:-1]
            for i in range(len(parts)):
                self.by_dotted.setdefault(".".join(parts[i:]), []).append(rel)

    def module_file(self, importer: str, module: str | None, level: int) -> str | None:
        if level:
            base = list(Path(importer).parent.parts)
            if level > 1:
                base = base[: len(base) - (level - 1)]
            dotted = ".".join(base + (module.split(".") if module else []))
            matches = [r for r in self.by_dotted.get(dotted, []) if ".".join(Path(r).with_suffix("").parts) in (dotted, dotted + ".__init__")]
        else:
            matches = self.by_dotted.get(module or "", [])
        return matches[0] if len(matches) == 1 else None

    def function(self, importer: str, module: str | None, level: int, name: str) -> tuple[FuncDef, str] | None:
        target = self.module_file(importer, module, level)
        if target is None:
            return None
        fn = self.top_level.get(target, {}).get(name)
        return (fn, target) if fn is not None else None

    def string_tuple(self, importer: str, name: str, tree: ast.Module) -> list[str] | None:
        """A module-level tuple/list of string literals named `name`, defined
        in `importer` or imported into it from one of the repo's modules."""
        own = self.string_tuples.get(importer, {}).get(name)
        if own is not None:
            return own
        # Once per file: a loop-by-loop rescan made v1.15.4 walk aming-claw's
        # files ~1,800 extra times (bug #91).
        bindings = self._bindings.get(id(tree))
        if bindings is None:
            bindings = self._bindings[id(tree)] = _import_bindings(tree)
        binding = bindings.get(name)
        if binding is None or binding[2] is None:
            return None
        target = self.module_file(importer, binding[0], binding[1])
        return self.string_tuples.get(target, {}).get(binding[2]) if target else None

    def method_of(self, class_name: str, name: str) -> tuple[FuncDef, str] | None:
        """`name` on the one class called `class_name` in the repo."""
        defs = self.class_methods.get(class_name, [])
        if len(defs) != 1:
            return None
        own, rel = defs[0]
        return (own[name], rel) if name in own else None

    def unique_method(self, name: str) -> tuple[FuncDef, str] | None:
        """The one method named `name` in the whole repo, if exactly one
        class defines it: `self.mcp.tool(module.analyze_dns_packets)` in a
        loop over plugin objects (mcpcap/mcpcap), where `module`'s class is
        only known at runtime but the method name is unambiguous."""
        defs = self.methods.get(name, [])
        return defs[0] if len(defs) == 1 else None


def _module_string_tuples(tree: ast.Module) -> dict[str, list[str]]:
    """`NAMES = ("a", "b")` / `NAMES: Final[tuple[str, ...]] = (...)` at
    module level: name -> the strings."""
    out: dict[str, list[str]] = {}
    for n in tree.body:
        target = n.targets[0] if isinstance(n, ast.Assign) and len(n.targets) == 1 else (
            n.target if isinstance(n, ast.AnnAssign) else None)
        value = n.value if isinstance(n, (ast.Assign, ast.AnnAssign)) else None
        if (isinstance(target, ast.Name) and isinstance(value, (ast.Tuple, ast.List)) and value.elts
                and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in value.elts)):
            out[target.id] = [e.value for e in value.elts]
    return out


def _getattr_method_site(ref: ast.expr, loop_var: str, tree: ast.Module, call: ast.Call, repo: "_RepoFunctions"):
    """`getattr(obj, loop_var)` where `obj = SomeClass(...)` in the same
    function: the class name, else None."""
    if not (isinstance(ref, ast.Call) and isinstance(ref.func, ast.Name) and ref.func.id == "getattr"
            and len(ref.args) == 2 and isinstance(ref.args[0], ast.Name)
            and isinstance(ref.args[1], ast.Name) and ref.args[1].id == loop_var):
        return None
    obj = ref.args[0].id
    scope = next((f for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                  and any(n is call for n in ast.walk(f))), tree)
    classes = {
        n.value.func.id for n in ast.walk(scope)
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == obj for t in n.targets)
        and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Name)
    }
    return classes.pop() if len(classes) == 1 else None


def _import_bindings(tree: ast.Module) -> dict[str, tuple[str | None, int, str | None]]:
    """Local name -> (module, level, imported name or None for a module)."""
    bindings: dict[str, tuple[str | None, int, str | None]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for a in node.names:
                bindings[a.asname or a.name] = (node.module, node.level, a.name)
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    bindings[a.asname] = (a.name, 0, None)
    return bindings


def _enclosing_class(tree: ast.Module, node: ast.AST) -> ast.ClassDef | None:
    best = None
    for n in ast.walk(tree):
        if isinstance(n, ast.ClassDef):
            end = getattr(n, "end_lineno", None) or n.lineno
            if n.lineno <= node.lineno <= end and (best is None or n.lineno > best.lineno):
                best = n
    return best


def _is_runtime_typed_closure(fn: FuncDef, tree: ast.Module) -> bool:
    """A tool function nested in a factory whose parameter types are the
    factory's own arguments (`def handler(params: model, headers: dict = None)`
    inside `create_handler(api, model, ...)`): one generic handler per
    generated operation, typed by a model built at runtime. The schema clients
    see comes from that runtime model, not from this signature, so a static
    read of the other params' defaults isn't evidence of what's advertised.
    Verified FP: cuga-project/cuga-agent adapter.py, where the server's own
    caller always fills `headers` and the model never sees it."""
    for outer in ast.walk(tree):
        if not isinstance(outer, (ast.FunctionDef, ast.AsyncFunctionDef)) or outer is fn:
            continue
        if not any(n is fn for n in outer.body):
            continue
        outer_params = {a.arg for a in outer.args.args + outer.args.kwonlyargs}
        return any(
            isinstance(a.annotation, ast.Name) and a.annotation.id in outer_params
            for a in fn.args.args + fn.args.kwonlyargs
        )
    return False


def _resolve_function_ref(
    ref: ast.expr, site: ast.AST, tree: ast.Module, file: str, repo: _RepoFunctions | None,
) -> tuple[FuncDef, str] | None:
    """The function definition a registration call's argument refers to, and
    the file it lives in: a name in the enclosing scope or at module level, a
    name imported from another module in the repo, `self.method` on the
    enclosing class, or `module.func` through an imported module."""
    if isinstance(ref, ast.Name):
        fn = _resolve_direct_call_function(ref.id, _enclosing_scope(tree, site))
        if fn is None:
            fn = _resolve_direct_call_function(ref.id, tree)
        if fn is not None:
            return fn, file
        binding = _import_bindings(tree).get(ref.id)
        if repo is not None and binding and binding[2] is not None:
            module, level, name = binding
            return repo.function(file, module, level, name)
        return None
    if isinstance(ref, ast.Attribute) and isinstance(ref.value, ast.Name):
        if ref.value.id == "self":
            cls = _enclosing_class(tree, site)
            if cls is None:
                return None
            for n in cls.body:
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == ref.attr:
                    return n, file
            return None
        binding = _import_bindings(tree).get(ref.value.id)
        if repo is not None and binding:
            module, level, name = binding
            dotted = module if name is None else ".".join(p for p in (module, name) if p)
            return repo.function(file, dotted, level if name is not None else 0, ref.attr)
        if repo is not None and not binding:
            return repo.unique_method(ref.attr)
    return None


def _fastmcp_tool_classes(tree: ast.Module) -> set[str]:
    """Local names bound to a FastMCP tool class (`Tool`, `FunctionTool`),
    so `Tool.from_function` isn't confused with LangChain's
    `Tool.from_function`/`StructuredTool.from_function`."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and not node.level and (
            node.module == "fastmcp" or node.module.startswith(("fastmcp.", "mcp.server.fastmcp"))
        ):
            names.update(a.asname or a.name for a in node.names if a.name.endswith("Tool"))
    return names


def _repo_tool_subclasses(trees: list[tuple[str, ast.Module]]) -> set[str]:
    """Names of a repo's own classes that subclass a FastMCP tool class,
    directly or through each other, so `ToonFunctionTool.from_function(fn)`
    counts like `FunctionTool.from_function(fn)` (keboola/mcp-server: every
    tool goes through local `FunctionTool` subclasses)."""
    classes = []
    for _, tree in trees:
        fastmcp_names = _fastmcp_tool_classes(tree)  # once per file: _models.py files hold thousands of classes
        classes.extend((n, fastmcp_names) for n in ast.walk(tree) if isinstance(n, ast.ClassDef))
    found: set[str] = set()
    changed = True
    while changed:
        changed = False
        for cls, fastmcp_names in classes:
            if cls.name in found:
                continue
            if any(_class_bases_include(cls, b) for b in fastmcp_names | found):
                found.add(cls.name)
                changed = True
    return found


def _file_tool_classes(tree: ast.Module, custom_tool_classes: set[str]) -> set[str]:
    """FastMCP tool class names usable in this file, including the repo's
    own subclasses, defined here or imported (possibly under an alias:
    keboola imports `PlainFunctionTool as FunctionTool`)."""
    names = _fastmcp_tool_classes(tree)
    if not custom_tool_classes:
        return names
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name in custom_tool_classes:
            names.add(node.name)
        elif isinstance(node, ast.ImportFrom):
            names.update(a.asname or a.name for a in node.names if a.name in custom_tool_classes)
    return names


def _is_tool_from_function(node: ast.Call, tool_classes: set[str]) -> bool:
    func = node.func
    if not (isinstance(func, ast.Attribute) and func.attr == "from_function"):
        return False
    owner = func.value
    if isinstance(owner, ast.Name):
        return owner.id in tool_classes
    root = owner
    while isinstance(root, ast.Attribute):
        root = root.value
    return isinstance(owner, ast.Attribute) and owner.attr.endswith("Tool") and isinstance(root, ast.Name) and root.id == "fastmcp"


def _receiver_name(node: ast.Call) -> str:
    """`mcp` for `mcp.tool(fn)` / `self.mcp.add_tool(fn)` / `mcp.tool()(fn)`."""
    func = node.func.func if isinstance(node.func, ast.Call) else node.func
    value = func.value if isinstance(func, ast.Attribute) else None
    if isinstance(value, ast.Name):
        return value.id
    if isinstance(value, ast.Attribute):
        return value.attr
    return ""


def _registration_sites(node: ast.Call, tool_classes: set[str]) -> tuple[ast.expr, ast.Call] | None:
    """(function reference, call carrying name=/description= kwargs) for the
    by-reference registration forms FastMCP documents besides the
    decorator: `mcp.tool(fn)`, `mcp.tool(...)(fn)` (the decorator applied
    by hand, e.g. `mcp.tool()(self.get_regions)` in
    openstack-kr/python-openstackmcp-server), `mcp.add_tool(fn)`, and
    `mcp.add_tool(Tool.from_function(fn, ...))`."""
    func = node.func
    if _is_tool_from_function(node, tool_classes):
        # `Tool.from_function(fn, name=...)` defines a tool wherever it's
        # registered: inside add_tool, or collected into a list and added in
        # a loop (fancyboi999/daily-hot-mcp, 31 tools). Counted here, once.
        ref = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "fn"), None)
        return (ref, node) if ref is not None else None
    if not node.args:
        return None
    ref = node.args[0]
    if isinstance(func, ast.Call) and isinstance(func.func, ast.Attribute) and func.func.attr in FASTMCP_DECORATOR_NAMES:
        return ref, func
    if isinstance(func, ast.Attribute) and func.attr == "add_tool":
        if isinstance(ref, ast.Call) and _is_tool_from_function(ref, tool_classes):
            return None
        return ref, node
    if isinstance(func, ast.Attribute) and func.attr in FASTMCP_DECORATOR_NAMES:
        return ref, node
    return None


def _is_wraps_forwarder(fn: FuncDef) -> bool:
    """`@wraps(fn) def wrapper(*args, **kwargs)`: the generic forwarder a
    decorator registers in place of the function it wraps. Its name and
    signature are the wrapped function's at runtime, so it isn't a tool of
    its own; the functions decorated with that decorator are."""
    a = fn.args
    if a.args or a.posonlyargs or a.kwonlyargs or not (a.vararg or a.kwarg):
        return False
    for dec in fn.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if (isinstance(target, ast.Name) and target.id == "wraps") or (
            isinstance(target, ast.Attribute) and target.attr == "wraps"
        ):
            return True
    return False


def _find_direct_call_tools(
    tree: ast.Module,
    file: str,
    alias_registry: dict[str, bool] | None = None,
    error_handling_registry: dict[str, bool] | None = None,
    plain_string_ok: bool = True,
    repo: _RepoFunctions | None = None,
    imports_fastmcp: bool = True,
    repo_uses_fastmcp: bool = False,
    custom_tool_classes: set[str] = frozenset(),
) -> list[ToolFinding]:
    """FastMCP's `.tool()` also supports a direct call form — the function
    passed as a positional argument rather than used as a decorator:
    `provider.tool(some_func, name="...", description="...")`, confirmed
    directly against FastMCP's own docstring for this method ("direct
    function call" is one of its documented calling patterns) — and real on
    `qdrant/mcp-server-qdrant`, the official Qdrant MCP server, where both of
    its tools are registered this way and neither was detected before this.

    The other by-reference forms (see `_registration_sites`) only count in a
    file that imports FastMCP, since agent frameworks (pydantic-ai, others)
    have their own `.tool(fn)`/`.add_tool(fn)`. Without a literal `name=`, a
    tool is only reported when its function resolves (the name is then the
    function's own, as FastMCP derives it); see `_resolve_function_ref`."""
    findings = []
    tool_classes = _file_tool_classes(tree, custom_tool_classes)
    # `for tool in (a, b, c): server.tool()(tool)` (tskovlund/mcp-score): a
    # loop variable over a literal tuple/list of function names stands for
    # each of them. Anything else a loop iterates is built at runtime, skipped.
    loop_refs: dict[int, tuple[str, list[ast.expr]]] = {}
    for loop in ast.walk(tree):
        if (isinstance(loop, (ast.For, ast.AsyncFor)) and isinstance(loop.target, ast.Name)
                and isinstance(loop.iter, (ast.Tuple, ast.List))
                and loop.iter.elts and all(isinstance(e, (ast.Name, ast.Attribute)) for e in loop.iter.elts)):
            for stmt in loop.body:
                for inner in ast.walk(stmt):
                    if isinstance(inner, ast.Call):
                        loop_refs[id(inner)] = (loop.target.id, list(loop.iter.elts))
    # `for method in TOOL_METHODS: server.add_tool(getattr(tools, method), name=method)`
    # over a module-level tuple of method names, `tools = ToolSet(...)`
    # (Evil0ctal/Douyin_TikTok_Download_API, 8 tools, 0 found before).
    loop_names: dict[int, tuple[str, list[str]]] = {}
    if repo is not None:
        for loop in ast.walk(tree):
            if (isinstance(loop, (ast.For, ast.AsyncFor)) and isinstance(loop.target, ast.Name)
                    and isinstance(loop.iter, ast.Name)):
                names = repo.string_tuple(file, loop.iter.id, tree)
                if not names:
                    continue
                for stmt in loop.body:
                    for inner in ast.walk(stmt):
                        if isinstance(inner, ast.Call):
                            loop_names[id(inner)] = (loop.target.id, names)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        site = _registration_sites(node, tool_classes)
        if site is None:
            continue
        ref, kw_call = site
        name_override = _kwarg_str(kw_call, "name")
        legacy = (
            kw_call is node and isinstance(node.func, ast.Attribute)
            and node.func.attr in FASTMCP_DECORATOR_NAMES and isinstance(ref, ast.Name)
            and name_override is not None
        )
        # A module that registers onto a server passed in as a parameter
        # often doesn't import FastMCP itself (Raudbjorn/MDMAI:
        # `mcp_server.tool()(start_session)`); accepted when the repo uses
        # FastMCP and the receiver is named like a server.
        receiver_ok = repo_uses_fastmcp and re.search(r"mcp|server", _receiver_name(node), re.I)
        if not (legacy or _is_tool_from_function(kw_call, tool_classes)
                or imports_fastmcp or receiver_ok):
            continue
        by_name = loop_names.get(id(node))
        if by_name is not None and name_override is None:
            cls = _getattr_method_site(ref, by_name[0], tree, node, repo)
            if cls is not None:
                resolved = [repo.method_of(cls, n) for n in by_name[1]]
                if all(resolved):  # every name a method of that class, else skip them all
                    for fn_node, fn_file in resolved:
                        findings.append(_analyze_function_as_tool(
                            fn_node, fn_file, _kwarg_str(kw_call, "description"), alias_registry, None,
                            _kwarg_str_list(kw_call, "exclude_args"), error_handling_registry,
                            plain_string_ok=plain_string_ok,
                        ))
                continue
        if not isinstance(ref, (ast.Name, ast.Attribute)):
            continue
        description_override = _kwarg_str(kw_call, "description") or ""
        refs = [ref]
        loop = loop_refs.get(id(node))
        if loop is not None and isinstance(ref, ast.Name) and ref.id == loop[0]:
            if name_override is not None:
                continue  # one literal name for several functions: ambiguous
            refs = loop[1]
        for one_ref in refs:
            resolved = _resolve_function_ref(one_ref, node, tree, file, repo)
            if resolved is not None:
                fn_node, fn_file = resolved
                if name_override is None and _is_wraps_forwarder(fn_node):
                    continue
                excluded_args = _kwarg_str_list(kw_call, "exclude_args")
                finding = _analyze_function_as_tool(
                    fn_node, fn_file, description_override or None, alias_registry, name_override,
                    excluded_args, error_handling_registry, plain_string_ok=plain_string_ok,
                )
                if fn_file == file and _is_runtime_typed_closure(fn_node, tree):
                    finding.issues = [i for i in finding.issues if i.check != "none_default_type"]
                findings.append(finding)
            elif name_override is not None:
                findings.append(_bare_direct_call_finding(name_override, description_override, file, node.lineno))
    return findings


def _collect_property_builder_funcs(tree: ast.Module) -> dict[str, ast.Dict]:
    """Same-file registry of zero-arg helper functions shaped like
    `def prop() -> ...: return {...}` — a way to share one JSON-schema
    property (or a small group of them, spread with `**`) across several
    tools' `inputSchema` rather than repeating the dict literal inline —
    verified against `blazickjp/arxiv-mcp-server`'s `_paper_id_property`/
    `_page_properties` helpers. Maps the function's name to its single
    returned dict literal; a function with any parameter, or whose body
    isn't exactly one `return {...}`, is left out — nothing to safely
    resolve without evaluating it."""
    registry: dict[str, ast.Dict] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        a = node.args
        if a.args or a.vararg or a.kwonlyargs or a.kwarg or a.posonlyargs:
            continue
        returns = [n for n in node.body if isinstance(n, ast.Return)]
        if len(returns) != 1 or not isinstance(returns[0].value, ast.Dict):
            continue
        registry[node.name] = returns[0].value
    return registry


def _resolve_property_dict(node: ast.expr | None, builders: dict[str, ast.Dict]) -> ast.Dict | None:
    """Resolves an inline dict literal directly, or a call to a known
    zero-arg property-builder function (`_collect_property_builder_funcs`)
    to its returned dict literal. A call to anything else — an unknown or
    parameterized function, a conditional, ... — is left unresolved rather
    than guessed at."""
    if isinstance(node, ast.Dict):
        return node
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.args and not node.keywords:
        return builders.get(node.func.id)
    return None


def _property_has_desc(pv: ast.Dict) -> bool:
    return any(isinstance(k, ast.Constant) and k.value == "description" for k in pv.keys)


def _self_attr_literal(tree: ast.Module, site: ast.AST, value: ast.expr | None) -> str | None:
    """The string a `self.<attr>` at `site` holds, when its class fixes it:
    a class attribute `attr = "x"`, an assignment `self.attr = "x"`, or a
    handler class that passes its name up with `super().__init__("x")`
    (the mcp-gsuite ToolHandler pattern, isdaniel/mcp_weather_server:
    `Tool(name=self.name, ...)` in 8 handler classes, 0 found before).
    Exactly one candidate, else None."""
    if not (isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name) and value.value.id == "self"):
        return None
    cls = _enclosing_class(tree, site)
    if cls is None:
        return None
    found: set[str] = set()
    for n in cls.body:
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == value.attr for t in n.targets):
            if isinstance(n.value, ast.Constant) and isinstance(n.value.value, str):
                found.add(n.value.value)
    for n in ast.walk(cls):
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str) and any(
            isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self" and t.attr == value.attr
            for t in n.targets
        ):
            found.add(n.value.value)
        elif (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "__init__"
              and isinstance(n.func.value, ast.Call) and isinstance(n.func.value.func, ast.Name)
              and n.func.value.func.id == "super"):
            # A positional first argument is the name (ToolHandler's only
            # constructor argument); for any other attribute, a keyword only.
            positional = n.args[0] if n.args and value.attr == "name" else None
            first = positional or next(
                (kw.value for kw in n.keywords if kw.arg in (value.attr, f"tool_{value.attr}")), None
            )
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                found.add(first.value)
    return found.pop() if len(found) == 1 else None


def _find_lowlevel_tools(tree: ast.Module, file: str) -> list[ToolFinding]:
    """Find Tool(name=..., description=..., inputSchema=...) constructor calls."""
    findings = []
    property_builders = _collect_property_builder_funcs(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name_id = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else None)
        if name_id != "Tool":
            continue
        name = _kwarg_str(node, "name")
        if name is None:
            name = _self_attr_literal(tree, node, next((kw.value for kw in node.keywords if kw.arg == "name"), None))
        if name is None:
            # A dynamic name (e.g. `Tool(name=tool.name, ...)` inside a loop over
            # a registry of tool objects — a real, common pattern for class-based
            # tool frameworks) can't be attributed to a single finding. Skip it
            # rather than emit a misleading "<unnamed>" report, matching the TS
            # analyzer's handling of an equally dynamic tool name.
            continue
        description = _kwarg_str(node, "description")
        if description is None:
            # pgtuner_mcp, SmartDB_MCP: `description=self.description`, a class attribute.
            description = _self_attr_literal(
                tree, node, next((kw.value for kw in node.keywords if kw.arg == "description"), None)
            ) or ""
        schema_kw = next((kw for kw in node.keywords if kw.arg == "inputSchema"), None)
        param_count = 0
        typed_param_count = 0
        param_names: list[str] = []
        required_param_names: list[str] = []
        param_types: dict[str, str] = {}
        if schema_kw is not None and isinstance(schema_kw.value, ast.Dict):
            for k, v in zip(schema_kw.value.keys, schema_kw.value.values):
                if isinstance(k, ast.Constant) and k.value == "required" and isinstance(v, ast.List):
                    required_param_names = [e.value for e in v.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                    continue
                if not (isinstance(k, ast.Constant) and k.value == "properties" and isinstance(v, ast.Dict)):
                    continue
                for pk, pv in zip(v.keys, v.values):
                    if pk is None:
                        # A `**spread_call()` entry — resolve and count each of
                        # its own properties individually, rather than as one
                        # opaque, always-undocumented property.
                        spread = _resolve_property_dict(pv, property_builders)
                        if spread is None:
                            param_count += 1
                            continue
                        for spk, spv in zip(spread.keys, spread.values):
                            param_count += 1
                            if isinstance(spk, ast.Constant) and isinstance(spk.value, str):
                                param_names.append(spk.value)
                                if json_type := _json_schema_type(spv):
                                    param_types[spk.value] = json_type
                            if isinstance(spv, ast.Dict) and _property_has_desc(spv):
                                typed_param_count += 1
                        continue
                    param_count += 1
                    if isinstance(pk, ast.Constant) and isinstance(pk.value, str):
                        param_names.append(pk.value)
                    resolved = _resolve_property_dict(pv, property_builders)
                    if isinstance(pk, ast.Constant) and isinstance(pk.value, str):
                        if json_type := _json_schema_type(resolved):
                            param_types[pk.value] = json_type
                    if resolved is not None and _property_has_desc(resolved):
                        typed_param_count += 1

        # required_param_names is only trustworthy when every property name was
        # itself resolved (a dynamic/unresolved property, or an unresolved
        # `**spread_call()`, means param_names is incomplete) — otherwise a
        # required name from an unresolved property wouldn't have a matching
        # entry in param_names, which schema_diff.py would misread as "newly
        # required" rather than "not statically visible".
        param_names_complete = len(param_names) == param_count
        if not param_names_complete:
            required_param_names = []

        finding = ToolFinding(
            name=name,
            file=file,
            line=node.lineno,
            has_description=bool(description.strip()),
            description_len=len(description.strip()),
            description_display_width=description_display_width(description.strip()),
            param_count=param_count,
            typed_param_count=typed_param_count,
            has_docstring_params=typed_param_count >= param_count and param_count > 0,
            has_try_except=True,  # not attributable to a single function body here
            has_bare_except=False,
            description_text=description,
            param_names=param_names,
            required_param_names=required_param_names,
            param_names_complete=param_names_complete,
            param_types=param_types,
        )
        if not finding.has_description:
            finding.issues.append(ToolIssue(
                name, file, node.lineno, "description",
                "Tool has no description. An agent cannot decide when to call this.",
                "error",
            ))
        elif finding.description_display_width < 10:
            finding.issues.append(ToolIssue(
                name, file, node.lineno, "description",
                f"Description is only {finding.description_len} chars — likely just restates the name.",
                "warning",
            ))
        if param_count and typed_param_count < param_count:
            finding.issues.append(ToolIssue(
                name, file, node.lineno, "param_docs",
                f"{param_count - typed_param_count}/{param_count} input schema properties have no description.",
                "warning",
            ))
        findings.append(finding)
    return findings


def _class_bases_include(cls_node: ast.ClassDef, name: str) -> bool:
    for base in cls_node.bases:
        base_name = base.attr if isinstance(base, ast.Attribute) else (base.id if isinstance(base, ast.Name) else None)
        if base_name == name:
            return True
    return False


def _tool_name_from_class_name(class_name: str) -> str:
    """Serena's own convention, verified directly against its
    `Tool.get_name_from_cls`: strip a trailing 'Tool' suffix, then convert
    CamelCase to snake_case (e.g. `ReadFileTool` -> `read_file`)."""
    name = class_name
    if name.endswith("Tool"):
        name = name[:-4]
    return "".join("_" + c.lower() if c.isupper() else c for c in name).lstrip("_")


def _repo_class_tool_bases(trees: list[tuple[str, ast.Module]]) -> set[str]:
    """`Tool` plus every repo class derived from it, directly or through each
    other. Found on `oraios/serena` v1.3.0: 8 real tools moved under a shared
    `EditingToolWithDiagnostics(Tool, ...)` base and vanished from the scan,
    which `--diff-against` then reported as 8 removed tools."""
    classes = [n for _, tree in trees for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
    found = {"Tool"}
    changed = True
    while changed:
        changed = False
        for cls in classes:
            if cls.name not in found and any(_class_bases_include(cls, b) for b in found):
                found.add(cls.name)
                changed = True
    return found


def _func_metadata_skip_names(trees: list[tuple[str, ast.Module]]) -> set[str]:
    """Parameter names a repo hides from its tool schemas via the MCP SDK's
    `func_metadata(fn, skip_names=[...])` — serena builds every class-based
    tool's schema this way and skips an injected `session_id` (named through a
    class constant, `cls.SESSION_ID_PARAM_NAME`), which was otherwise reported
    as a newly required parameter. Constants are resolved by name from any
    module- or class-level `NAME = "..."` assignment in the repo; anything
    unresolvable is ignored, never guessed."""
    constants: dict[str, str] = {}
    for _, tree in trees:
        for node in ast.walk(tree):
            if (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                    and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)):
                constants.setdefault(node.targets[0].id, node.value.value)
    names: set[str] = set()
    for _, tree in trees:
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            func_name = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else None)
            if func_name != "func_metadata":
                continue
            for kw in node.keywords:
                if kw.arg != "skip_names" or not isinstance(kw.value, (ast.List, ast.Tuple)):
                    continue
                for elt in kw.value.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        names.add(elt.value)
                    else:
                        ref = elt.attr if isinstance(elt, ast.Attribute) else (elt.id if isinstance(elt, ast.Name) else None)
                        if ref in constants:
                            names.add(constants[ref])
    return names - {"self", "cls"}


def _find_class_based_tools(
    tree: ast.Module,
    file: str,
    alias_registry: dict[str, bool] | None = None,
    error_handling_registry: dict[str, bool] | None = None,
    tool_bases: set[str] | None = None,
    skip_names: set[str] | None = None,
) -> list[ToolFinding]:
    """A class-based tool registry: `class XyzTool(Tool):` with an `apply()`
    method as the handler — no decorator, no `Tool(...)` constructor call
    anywhere. Verified against `oraios/serena` (28k+ stars, 0/30+ tools found
    before this): the tool name is derived from the class name itself (see
    `_tool_name_from_class_name`), the description is the class's own
    docstring rather than a decorator argument, and parameters come from
    `apply`'s signature/docstring exactly like any other tool function.
    Matched by base-class name only, like every other name-based registry in
    this module — doesn't verify the ancestor actually resolves to a real
    "Tool" base class."""
    findings = []
    bases = tool_bases or {"Tool"}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef) or not any(_class_bases_include(node, b) for b in bases):
            continue
        apply_fn = next(
            (n for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "apply"),
            None,
        )
        if apply_fn is None:
            continue
        class_doc = ast.get_docstring(node)
        findings.append(_analyze_function_as_tool(
            apply_fn, file,
            # None (not "") when there's no class docstring, so
            # _analyze_function_as_tool falls back to apply()'s own docstring
            # instead of reporting "no description" — serena's own tools_base.py
            # documents apply()'s docstring, not the class's, as what's actually
            # shown to the model (get_apply_docstring_from_cls), and several real
            # tool classes (e.g. SearchForPatternTool, SafeDeleteSymbol) only ever
            # docstring the apply method, never the class itself.
            description_override=class_doc.strip() if class_doc else None,
            alias_registry=alias_registry,
            name_override=_tool_name_from_class_name(node.name),
            excluded_arg_names=skip_names,
            error_handling_registry=error_handling_registry,
        ))
    return findings


_JS_TEST_SUFFIXES = tuple(f".{kind}.{ext}" for kind in ("test", "spec") for ext in ("ts", "tsx", "js", "jsx", "mjs", "cjs"))


# Excludes files that can never be part of a tool's reachable execution
# path, so quality/tool-finding never registers a "tool" defined in one and
# the security scans never flag a call inside one as if a model argument
# could reach it. Started as test-file exclusion only; broadened to a
# `scripts/` path component after a real false positive: arxiv-mcp-server's
# scripts/smoke_installed_wheel.py builds a venv and installs a wheel via
# fixed, non-tool-derived subprocess.run() calls purely to smoke-test a
# release — flagged by the dangerous-exec check exactly like tool code
# would be. Breadth-checked before broadening: a `scripts/` directory full
# of release/build subprocess calls unrelated to any tool is a common
# convention repo-wide (aws/chalice, colobot/colobot, diem/diem and others
# all follow it), not a one-off. Deliberately narrow to `scripts/` — not
# `tools/`, which in some repos is genuinely where tool implementations
# live.
# Broadened again to `benchmarks/` after a second real false positive:
# MinishLab/semble's benchmarks/ and benchmarks/baselines/ shell out to
# competing CLI tools (ripgrep-style baselines) purely to compare
# performance — 21 of 22 dangerous-exec flags on that repo were in these
# directories, none of them reachable from either of its 2 real MCP tools.
# Breadth-checked the same way as `scripts/`: a top-level `benchmarks/`
# directory full of subprocess calls unrelated to any tool is a common,
# independently-authored convention (pypa/pipenv, pytorch/xla,
# facebookexperimental/hermit and others all follow it), not a one-off.
# A repo can genuinely contain the same source file at two paths — most
# commonly a vendored/bundled copy shipped alongside the original for
# packaging (e.g. a Blender addon's root-level addon.py also copied into
# src/*/bundled/ so it can be zipped into the distributable plugin).
# Scanning both copies independently double-counts every finding in that
# file: the same eval/exec call, the same tool, the same SSRF hit, each
# reported twice under different paths. Worse, each repo-level security
# check's score penalty is capped by *occurrence count*
# (SECURITY_CHECK_CAP), so a duplicated file can push a single real finding
# over the cap and inflate the penalty, or — for tools — duplicate a clean
# tool's positive contribution to the quality score. Keeping only the first
# occurrence of each byte-identical file (by content hash, first-seen order)
# fixes both directions without needing to know *why* the duplicate exists.
def _dedupe_by_content(files: list[Path]) -> list[Path]:
    seen: set[str] = set()
    result = []
    for f in files:
        try:
            digest = hashlib.sha256(f.read_bytes()).hexdigest()
        except OSError:
            result.append(f)
            continue
        if digest in seen:
            continue
        seen.add(digest)
        result.append(f)
    return result


_PY_TEST_CONTENT = re.compile(
    r"^\s*(?:async\s+)?def test_|^class Test|^\s*(?:import|from)\s+(?:pytest|unittest)\b", re.M
)
_PY_MCP_IMPORT = re.compile(r"^\s*(?:import|from)\s+(?:mcp|fastmcp)\b", re.M)
# A register_*(mcp) module gets the server passed in, so it decorates tools
# without importing an MCP library (jesse-ai/jesse's significance_test.py).
_PY_TOOL_DECORATOR = re.compile(r"^\s*@\w+(?:\.\w+)*\.tool\b", re.M)


def _is_auxiliary_file(path: Path, root: Path | None = None) -> bool:
    # Folder names count only inside the scanned repo: a server cloned under
    # ~/tests/ or ~/scripts/ had every file skipped and 0 tools found (bug #124).
    parts = path.relative_to(root).parts[:-1] if root else path.parts
    name = path.name
    if name.endswith("_test.go"):
        return True  # enforced by the Go toolchain
    if name == "conftest.py":
        return True  # pytest setup wherever it sits (jupyter-mcp-server's examples/cli/)
    if name.startswith("test_") or name.endswith("_test.py"):
        # Only a naming convention in Python: oaslananka/kicad-mcp-pro keeps 4
        # real tools in tools/test_points.py (test points on a PCB). Outside a
        # test folder, such a file is source when it imports an MCP server
        # library and holds no tests; a test harness script without pytest
        # functions (pal-mcp-server's communication_simulator_test.py) still isn't.
        if any(part in ("test", "tests") for part in parts):
            return True
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return True
        is_server = _PY_MCP_IMPORT.search(text) or _PY_TOOL_DECORATOR.search(text)
        return not (is_server and not _PY_TEST_CONTENT.search(text))
    if name.endswith(_JS_TEST_SUFFIXES):
        return True
    return any(part in ("test", "tests", "scripts", "benchmarks", "e2e") or _is_test_dir_name(part) for part in parts)


def _is_test_dir_name(part: str) -> bool:
    # tests_integ/, integration_tests/, e2e-tests/ (strands-agents/harness-sdk's echo
    # server), testkit-*/. Same rule as the TypeScript analyzer.
    from .ts_analyzer import is_test_dir_name

    return is_test_dir_name(part)


# Third-party or generated code committed into a repo: vendored libraries,
# minified bundles, Next.js build chunks. Graded as the server's own code, they
# gave codanna 4 SSRF warnings from d3.min.js/sigma.min.js and rustunnel 3 from
# its built dashboard (`_next/static/chunks/main-bbec9bd66563fde8.js`).
_VENDORED_DIRS = {"vendor", "vendored", "_next"}
_BUNDLE_NAME = re.compile(r"\.(?:min|bundle)\.[cm]?js$|[-.][0-9a-f]{16,}\.[cm]?js$")
# Folders of scripts no agent can reach: benchmarks, experiments, archived
# code, docs. Seen on 7 of 17 Rust MCP repos (2026-10-18): biomcp's
# architecture/experiments/ and lean-ctx's _archive/bench/ set their security
# grade. Two exceptions keep real server code in: a source folder above it
# (apify-mcp-server's tools live in src/tools/docs/), and a folder that holds
# graded tools (oaslananka's rhinomcp runs MCP servers from experiments/).
_NOT_SERVER_DIRS = {"bench", "benches", "benchmark", "benchmarks", "experiments", "experiment",
                    "_archive", "archive", "docs", "fixtures"}
_SOURCE_DIRS = {"src", "lib", "tools", "app", "server", "pkg", "internal"}


def _is_vendored(rel: Path) -> bool:
    return bool(_VENDORED_DIRS & set(rel.parts[:-1])) or bool(_BUNDLE_NAME.search(rel.name))


def _not_server_code(rel: Path, tool_files: set[str]) -> bool:
    for k, part in enumerate(rel.parts[:-1]):
        if part in _SOURCE_DIRS:
            return False
        if part in _NOT_SERVER_DIRS:
            prefix = Path(*rel.parts[: k + 1])
            return not any(Path(f).is_relative_to(prefix) for f in tool_files)
    return False


_RUST_TEST_ATTR = re.compile(r"#\[(?:cfg\(test\)|test|tokio::test)\b")


def _is_rust_test_file(path: Path, root: Path, read: bool = True) -> bool:
    if path.name == "tests.rs" or path.name.endswith(("_test.rs", "_tests.rs")):
        return True
    if any(part in ("tests", "benches") for part in path.relative_to(root).parts[:-1]):
        return True
    if not read:
        return False
    try:
        return bool(_RUST_TEST_ATTR.search(path.read_text(encoding="utf-8", errors="ignore")))
    except OSError:
        return False


def _rust_test_lines(text: str) -> list[tuple[int, int]]:
    from .rs_analyzer import test_line_ranges
    return test_line_ranges(text.encode())


def _scan_secrets(py_files: list[Path], root: Path | None = None) -> list[RepoIssue]:
    issues = []
    for f in py_files:
        if _is_auxiliary_file(f, root):
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        # Rust tests live in the same file (`#[cfg(test)] mod tests`), with fake keys.
        test_lines = _rust_test_lines(text) if f.suffix == ".rs" else ()
        for i, line in enumerate(text.splitlines(), start=1):
            if SECRET_PATTERN.search(line) and not any(a <= i <= b for a, b in test_lines):
                issues.append(RepoIssue(
                    "secrets",
                    f"{f.name}:{i} looks like a hardcoded credential.",
                    "error",
                    "security",
                    file=_rel(f, root), line=i,
                ))
    return issues


# Directories that hold installed or generated code, not the repo's own source.
# Scanning them reports third-party code (pip, typing_extensions, ...) as the
# server's own findings, and can hide a missing-tests warning.
def _has_license(root: Path) -> bool:
    """A LICENSE in the scanned folder, or in a parent up to the enclosing git
    repo's root: a server scanned as a subfolder of a monorepo (rhinomcp/server,
    awslabs/mcp's src/*) is covered by the repo's LICENSE. Outside a git repo
    only the scanned folder counts, so a stray ~/LICENSE never does."""
    dirs = [root]
    if not (root / ".git").exists():
        parents = list(root.parents)
        git_root = next((i for i, d in enumerate(parents) if (d / ".git").exists()), None)
        if git_root is not None:
            dirs += parents[: git_root + 1]
    return any(p.is_file() for d in dirs for p in d.glob("LICENSE*"))


_NON_REPO_DIRS = {".git", "venv", ".venv", "node_modules", "site-packages", ".tox", ".nox", "__pycache__"}
_JS_BUILD_DIRS = {"dist", "build", "out"}  # same as ts_analyzer's skip list (plus any dot-folder)


def analyze_repo(root: Path) -> Report:
    # Lazy import: ts_analyzer/go_analyzer/rs_analyzer/security import ToolFinding/ToolIssue
    # from this module, so importing them at module load time would be circular.
    from .go_analyzer import find_go_tools
    from .rs_analyzer import find_rust_tools
    from .sdk_upgrade import scan_sdk_v2_breakage
    from .security import (
        scan_dangerous_exec,
        scan_prompt_injection,
        scan_ssrf,
        scan_unpinned_dependencies,
        scan_unsafe_deserialization,
    )
    from .ts_analyzer import find_ts_tools

    def in_repo(p: Path) -> bool:
        # Only look at the path *inside* the scanned repo, so a repo that itself
        # lives under a folder named venv/ isn't skipped wholesale.
        return not (set(p.relative_to(root).parts[:-1]) & _NON_REPO_DIRS)

    # is_file drops a broken symlink (jiangyi01/SpatialOmicsLab), which crashed the read.
    # sorted: rglob order differs across Python versions (3.13 changed it) and
    # filesystems, and the first of two identical files is the one kept.
    all_py_files = sorted(p for p in root.rglob("*.py") if in_repo(p) and p.is_file())
    py_files = _dedupe_by_content(all_py_files)

    trees: list[tuple[str, ast.Module]] = []
    unparseable: list[str] = []
    for f in py_files:
        if _is_auxiliary_file(f, root):
            continue
        try:
            # utf-8-sig: Python runs a file with a leading byte-order mark, but
            # ast.parse on a str rejects U+FEFF.
            tree = parse_python(f.read_text(encoding="utf-8-sig", errors="ignore"), str(f))
        except SyntaxError:
            unparseable.append(f.relative_to(root).as_posix())
            continue
        trees.append((f.relative_to(root).as_posix(), tree))

    # Repo-wide Field(description=...) type-alias registry, e.g.
    # `BestPracticeKeyParam = Annotated[str, Field(description="...")]` defined
    # in one file and imported/used as a parameter annotation in another.
    # Two passes catch a one-level alias-of-alias without full import resolution.
    alias_registry: dict[str, bool] = {}
    for _, tree in trees:
        _collect_field_aliases(tree, alias_registry)
    for _, tree in trees:
        _collect_field_aliases(tree, alias_registry)

    global _CONTEXT_NAMES, _MODEL_CLASSES
    _CONTEXT_NAMES = _collect_context_aliases(trees)
    _MODEL_CLASSES = _collect_model_classes(trees)
    error_handling_registry = _build_error_handling_registry(trees, _build_import_aliases(trees))

    plain_string_ok = _plain_string_docs_reach_model(trees)

    repo_functions = _RepoFunctions(trees)
    repo_uses_fastmcp = any(_imports_fastmcp(tree) for _, tree in trees)
    decorator_names = FASTMCP_DECORATOR_NAMES | _collect_tool_decorator_names(trees)
    custom_tool_classes = _repo_tool_subclasses(trees)
    class_tool_bases = _repo_class_tool_bases(trees)
    class_tool_skip_names = _func_metadata_skip_names(trees)
    disabled_kwargs = _collect_disabled_kwargs(trees)
    local_non_mcp_tool_modules = _local_non_mcp_tool_modules(trees)
    tools: list[ToolFinding] = []
    for rel, tree in trees:
        tools.extend(_find_fastmcp_tools(
            tree, rel, alias_registry, error_handling_registry, plain_string_ok, decorator_names,
            disabled_kwargs, local_non_mcp_tool_modules,
        ))
        tools.extend(_find_direct_call_tools(
            tree, rel, alias_registry, error_handling_registry, plain_string_ok,
            repo=repo_functions, imports_fastmcp=_imports_fastmcp(tree), repo_uses_fastmcp=repo_uses_fastmcp,
            custom_tool_classes=custom_tool_classes,
        ))
        tools.extend(_find_lowlevel_tools(tree, rel))
        tools.extend(_find_class_based_tools(
            tree, rel, alias_registry, error_handling_registry,
            tool_bases=class_tool_bases, skip_names=class_tool_skip_names,
        ))

    mount_namespace_map = _build_mount_namespace_map(trees)
    for t in tools:
        namespace = mount_namespace_map.get(t.file)
        if namespace:
            t.name = f"{namespace}_{t.name}"
            for issue in t.issues:
                issue.tool = t.name

    ts_tools, ts_unparseable = find_ts_tools(root)
    tools.extend(ts_tools)
    unparseable.extend(ts_unparseable)

    go_tools, go_unparseable = find_go_tools(root)
    tools.extend(go_tools)
    unparseable.extend(go_unparseable)

    rs_tools, rs_unparseable = find_rust_tools(root)
    tools.extend(rs_tools)
    unparseable.extend(rs_unparseable)

    scan_prompt_injection(tools)

    stdio = _runs_over_stdio(trees)
    agent_files = {rel for rel, tree in trees if _agent_framework_file(rel, tree)}
    network_files = {rel for rel, tree in trees if _runs_over_network_only(tree)}
    for t in tools:
        # Python evidence gates Python tools only: find_ts_tools applies its own stdio
        # check, and a pure TypeScript repo has no Python trees, so this dropped every
        # TS stdout_write finding (bug #135).
        if not t.file.endswith(".py"):
            continue
        if not stdio or t.file in agent_files or t.file in network_files:
            t.issues = [i for i in t.issues if i.check != "stdout_write"]

    repo_issues: list[RepoIssue] = []

    invalid_names = sorted({t.name for t in tools if not VALID_TOOL_NAME.match(t.name)})
    if invalid_names:
        repo_issues.append(RepoIssue(
            "tool_name",
            f"{len(invalid_names)} tool name(s) violate the spec's Tool Names guidance "
            f"(1-128 chars; only A-Z a-z 0-9 _ - .): {', '.join(invalid_names[:5])}"
            + ("…" if len(invalid_names) > 5 else ""),
            "warning",
        ))
    standalone_files = _find_standalone_entrypoint_files(trees, set(mount_namespace_map))
    branch_paths = {rel: _if_branch_paths(tree) for rel, tree in trees}
    seen_by_group: dict[str, dict[str, list[ToolFinding]]] = {}

    # Bug #115: a monorepo of separately published servers (arhancanli/canlicapital:
    # 14 packages, `find_tool` in both mcp-canli and mcp-quant) is many servers, not
    # one, so names are only compared within the nearest package.
    manifests = ("package.json", "pyproject.toml", "setup.py", "go.mod", "Cargo.toml")
    package_roots: dict[str, str] = {}

    def package_root(rel: str) -> str:
        d = Path(rel).parent
        while True:
            key = str(d)
            if key in package_roots:
                return package_roots[key]
            if any((Path(root) / d / m).is_file() for m in manifests) or d == d.parent:
                package_roots[key] = key
                return key
            d = d.parent

    for t in tools:
        # A Python tool and a TS/Go tool of the same name are two servers, not one
        # (dealfluence/adeu ships a Python and a Node server with the same tools).
        lang = Path(t.file).suffix.lstrip(".")
        lang = lang if lang in ("py", "go", "rs") else "ts"
        group = t.file if t.file in standalone_files else f"__default__:{lang}:{package_root(t.file)}"
        seen_by_group.setdefault(group, {}).setdefault(t.name, []).append(t)

    def _is_duplicate(same_name: list[ToolFinding]) -> bool:
        # Duplicate if any two of them can be registered together: different
        # files, or the same file outside opposite arms of one `if`.
        for i, a in enumerate(same_name):
            for b in same_name[i + 1:]:
                paths = branch_paths.get(a.file)
                if a.file != b.file or paths is None or not _mutually_exclusive(
                    paths.get(a.line, ()), paths.get(b.line, ())
                ):
                    return True
        return False
    # Tools an agent can't tell apart by description (see lookalike.py for why this is narrow).
    from .lookalike import find_indistinguishable_tools, message as lookalike_message
    by_name = {t.name: t for t in tools}
    for a, b in find_indistinguishable_tools([(t.name, t.description_text) for t in tools]):
        for this, other in ((a, b), (b, a)):
            t = by_name[this]
            t.issues.append(ToolIssue(t.name, t.file, t.line, "indistinguishable_description",
                                      lookalike_message(other), "warning"))

    duplicate_names = sorted({
        n for bucket in seen_by_group.values() for n, same_name in bucket.items()
        if len(same_name) > 1 and _is_duplicate(same_name)
    })
    if duplicate_names:
        repo_issues.append(RepoIssue(
            "tool_name",
            f"{len(duplicate_names)} tool name(s) are declared more than once, violating the "
            f"spec's 'SHOULD be unique within a server' guidance: {', '.join(duplicate_names[:5])}"
            + ("…" if len(duplicate_names) > 5 else ""),
            "warning",
        ))

    if unparseable:
        repo_issues.append(RepoIssue(
            "parse_error",
            f"{len(unparseable)} file(s) could not be parsed and were skipped — results below may be "
            f"incomplete. This usually means the file uses syntax newer than the Python running "
            f"mcp-doctor (e.g. `match` statements need Python >=3.10). Skipped: "
            + ", ".join(unparseable[:5]) + ("…" if len(unparseable) > 5 else ""),
            "error",
        ))

    # is_file: a directory like README_files/ (MaximeRivest/mcp2py) matches too.
    readme = next((p for p in root.glob("README*") if p.is_file()), None)
    readme_text = _readme_and_linked_docs_text(readme, root) if readme else ""
    if not readme:
        repo_issues.append(RepoIssue("readme", "No README found.", "error"))
    else:
        undocumented = [
            t.name for t in tools
            if t.name not in readme_text and not _DEPRECATED_RE.search(t.description_text)
        ]
        if undocumented:
            repo_issues.append(RepoIssue(
                "readme",
                f"{len(undocumented)} tool(s) not mentioned in README: {', '.join(undocumented[:5])}"
                + ("…" if len(undocumented) > 5 else ""),
                "warning",
            ))

    if not _has_license(root):
        repo_issues.append(RepoIssue("license", "No LICENSE file — undermines adoption.", "warning"))

    # Rust source, outside build output (target/) and vendored crates.
    rs_files = _dedupe_by_content(sorted(
        p for p in root.rglob("*.rs")
        if not ({"target", "vendor"} & set(p.relative_to(root).parts[:-1])) and in_repo(p)
        and not any(part.startswith(".") for part in p.relative_to(root).parts[:-1])
    ))
    has_tests = (
        any(in_repo(p) for pat in ("test_*.py", "*_test.py", "*.test.ts", "*.spec.ts", "*_test.go") for p in root.rglob(pat))
        or (root / "tests").is_dir()
        or any(in_repo(p) for p in root.rglob("__tests__"))
        # Rust keeps most tests next to the code (`#[cfg(test)] mod tests`), or in
        # a crate's own tests/ folder, a `tests.rs` or a `*_tests.rs` module.
        or any(_is_rust_test_file(p, root) for p in rs_files)
    )
    if not has_tests:
        repo_issues.append(RepoIssue("tests", "No test files found.", "warning"))

    # A manifest in a subfolder counts too: yvgude/lean-ctx keeps its Cargo.toml
    # in rust/, zhitongblog/solomd one per crate, and both were told their
    # dependencies weren't pinned. (Cargo.toml versions are caret ranges, held
    # to exact versions by Cargo.lock.)
    manifest_names = ("pyproject.toml", "requirements.txt", "setup.py", "package.json", "go.mod", "Cargo.toml")
    has_packaging = any((root / m).exists() for m in manifest_names) or any(
        # not a test helper's or the docs site's own package.json (n98-magerun2)
        in_repo(p) and not ({"target", "vendor", "test", "tests"} | _NOT_SERVER_DIRS) & set(p.relative_to(root).parts[:-1])
        for m in manifest_names for p in root.rglob(m)
    )
    if not has_packaging:
        repo_issues.append(RepoIssue("packaging", "No pyproject.toml/requirements.txt/setup.py/package.json/go.mod/Cargo.toml — dependencies aren't pinned.", "warning"))
    else:
        repo_issues.extend(scan_unpinned_dependencies(root))

    ts_js_files = sorted(
        p for p in root.rglob("*")
        # Bug #96: .mjs/.cjs/.mts/.cts were left out, so a server written as
        # ESM `.mjs` got no secrets or dangerous-exec checks at all.
        if p.suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
        and not p.name.endswith((".d.ts", ".d.mts", ".d.cts"))  # ambient type declarations — no executable code, ever
        and in_repo(p)
        # Bug #99: build output and hidden folders aren't the repo's source.
        # Tool discovery already skipped them; the security scan graded
        # chenlinyang/mcp-server-mysql on a 138k-line `.smithery/index.cjs` bundle.
        and not any(part in _JS_BUILD_DIRS or part.startswith(".") for part in p.relative_to(root).parts[:-1])
        and not _is_auxiliary_file(p, root)
    )
    go_files = sorted(
        p for p in root.rglob("*.go")
        if "vendor" not in p.relative_to(root).parts[:-1] and in_repo(p)
        and not _is_auxiliary_file(p, root)
    )
    # Filter before de-duplicating: a server file identical to a vendored or
    # benchmark copy must survive as the copy that's kept.
    own = sorted(p for p in all_py_files + ts_js_files + go_files if not _is_vendored(p.relative_to(root)))
    all_files = _dedupe_by_content(own)
    # Rust gets the secrets check only: the exec/SSRF patterns are Python/JS/Go calls.
    repo_issues.extend(_scan_secrets(all_files + [p for p in rs_files if not _is_rust_test_file(p, root, read=False)], root))
    # Exec, SSRF and deserialization ask whether an agent can reach the call, so
    # benchmark, experiment, archive and docs scripts are left out of them.
    tool_files = {t.file for t in tools}
    reachable = _dedupe_by_content([p for p in own if not _not_server_code(p.relative_to(root), tool_files)])
    repo_issues.extend(scan_dangerous_exec(reachable, root))
    repo_issues.extend(scan_ssrf(reachable, root))
    repo_issues.extend(scan_unsafe_deserialization([p for p in reachable if p.suffix == ".py"], root))
    # Not scored: a crash on install is shown as an error, but the grade measures the tools.
    repo_issues.extend(scan_sdk_v2_breakage(root, trees))

    score = 0
    max_score = 0
    security_score = 0
    security_max_score = 0

    for t in tools:
        max_score += 10
        security_max_score += 10
        score += 10
        security_score += 10
        for issue in t.issues:
            penalty = 3 if issue.severity == "error" else 1
            if issue.category == "security":
                security_score -= penalty
            else:
                score -= penalty

    max_score += 10  # readme presence
    if readme:
        score += 10
    max_score += 5  # license
    if not any(i.check == "license" for i in repo_issues):
        score += 5
    max_score += 5  # tests
    if has_tests:
        score += 5
    max_score += 5  # packaging
    if not any(i.check == "packaging" for i in repo_issues):
        score += 5

    # Flat repo-wide security baseline, independent of tool count: the four
    # pattern-scan checks below apply across the whole codebase regardless of
    # how many (if any) tools were found, so — unlike quality, where per-tool
    # findings dominate max_score — a repo with 0 tools would otherwise have
    # no positive security max_score at all and any single finding would
    # floor it straight to a nonsensical 0%.
    security_max_score += 20
    security_score += 20

    # Each repo-level security check's scoring impact is capped at 3
    # occurrences (every instance still appears in repo_issues/JSON output in
    # full) — a systemic pattern across many files (e.g. a proxy server's
    # entire purpose being to forward caller-supplied URLs, which trips the
    # SSRF heuristic on every call site) shouldn't manufacture an artificially
    # catastrophic score just by being repeated, when a human reviewer would
    # weight "this pattern exists" once, not once per line it appears on.
    SECURITY_CHECK_WEIGHT = {
        "secrets": 5, "dangerous_exec": 5, "unsafe_deserialization": 5, "ssrf": 2,
        "unpinned_dependency": 2,
    }
    SECURITY_CHECK_CAP = 3
    security_check_counts: dict[str, int] = {}
    for i in repo_issues:
        if i.check in SECURITY_CHECK_WEIGHT:
            security_check_counts[i.check] = security_check_counts.get(i.check, 0) + 1
        elif i.check == "parse_error":
            score -= 5
        elif i.check == "tool_name":
            score -= 2
    for check, count in security_check_counts.items():
        security_score -= SECURITY_CHECK_WEIGHT[check] * min(count, SECURITY_CHECK_CAP)

    score = max(0, score)
    max_score = max(max_score, 1)
    security_score = max(0, security_score)
    security_max_score = max(security_max_score, 1)

    return Report(
        tools=tools, repo_issues=repo_issues, score=score, max_score=max_score,
        security_score=security_score, security_max_score=security_max_score,
    )
