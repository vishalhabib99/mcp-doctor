"""Auto-fix for the subset of mcp-doctor findings that are safe to apply
mechanically, without human judgment:

- a bare ``except:`` narrowed to ``except Exception:``
- a missing ``Args:`` docstring section stubbed in for a tool whose params
  have *no* documentation at all (docstring or ``Field(description=...)``)
- the undocumented params of a tool that already has a Google-style
  ``Args:`` section, Sphinx ``:param:`` fields or a NumPy ``Parameters``
  section, added in the same style
- a param that defaults to ``None`` but is typed as a bare non-nullable type
  (``name: str = None``) re-typed as ``str | None``, or ``Optional[str]`` when
  the file already imports ``Optional`` from typing; inside ``Annotated[...]``
  only the first element is wrapped, so the metadata stays put

With ``--llm`` (``llm_docs.Drafter``), the parameter entries get drafted
descriptions instead of TODO placeholders; without it nothing is written
that a person didn't.

Deliberately does not touch: missing/short descriptions (can't fabricate
real intent), untyped parameters (can't infer real types), wrapping a
function body in try/except (too invasive to do safely), or
mixed-style parameter documentation.
"""

from __future__ import annotations

import ast
import functools
import re
from pathlib import Path
from typing import TYPE_CHECKING

from .analyzer import (
    Report,
    ToolFinding,
    _ARGS_HEADING,
    _NUMPY_PARAM_HEADINGS,
    _NUMPY_UNDERLINE,
    _annotation_base_name,
    _annotation_rejects_none,
    _field_call_has_description,
    _get_docstring_sections,
    _get_numpy_documented_params,
    _get_sphinx_documented_params,
    _is_none_default,
    parse_python,
)

if TYPE_CHECKING:
    from .llm_docs import Drafter

_DOCSTRING_QUOTE = re.compile(r'^(\s*)(\'\'\'|""")(.*)\2\s*\n?$')
_CLOSING_QUOTE_ONLY = re.compile(r'^(\s*)(\'\'\'|""")\s*\n?$')
_CLOSING_QUOTE_TRAILING = re.compile(r'^(.*?)(\'\'\'|""")\s*\n?$')
# Same headings analyzer._ARGS_HEADING accepts, minus the Markdown variants:
# only a plain Google-style section is safe to append entries to.
_GOOGLE_ARGS_HEADING = re.compile(r"^\s*(Args|Arguments|Params|Parameters):\s*\n?$")
_PARTIAL_DOCS_MISSING = re.compile(r"^\d+ of \d+ parameters aren't documented: (.+?) — ")
_STUB_TEXT = "TODO: describe this parameter."


def _indent_of(line: str) -> str:
    return line[: len(line) - len(line.lstrip())]


def _fix_bare_except_in_source(source: str, tree: ast.Module) -> tuple[str, int]:
    lines = source.splitlines(keepends=True)
    count = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        for handler in node.handlers:
            if handler.type is not None:
                continue
            idx = handler.lineno - 1
            new_line = re.sub(r"except\s*:", "except Exception:", lines[idx], count=1)
            if new_line != lines[idx]:
                lines[idx] = new_line
                count += 1
    return "".join(lines), count


def _find_function_at_line(tree: ast.Module, lineno: int) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.lineno == lineno:
            return node
    return None


def _fully_undocumented_args(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str] | None:
    """Names of every param, if none of them have any documentation at all
    (an Args:, :param: or NumPy Parameters section, or Field(description=...)); None if some do
    (partial docs are handled by _append_to_args_section)."""
    all_args = fn.args.args
    args = [a for a in all_args if a.arg not in ("self", "cls")]
    if not args:
        return None

    docstring = ast.get_docstring(fn)
    doc_params = (
        _get_docstring_sections(docstring)
        | _get_sphinx_documented_params(docstring)
        | _get_numpy_documented_params(docstring)
    )

    defaults_by_arg = dict(zip(all_args[len(all_args) - len(fn.args.defaults):], fn.args.defaults))
    field_documented = {a.arg for a in args if _field_call_has_description(defaults_by_arg.get(a))}

    if doc_params | field_documented:
        return None

    return [a.arg for a in args]


def _apply_args_stub(
    lines: list[str], fn: ast.FunctionDef | ast.AsyncFunctionDef, arg_names: list[str],
    texts: dict[str, str] | None = None,
) -> bool:
    if not fn.body:
        return False
    doc_expr = fn.body[0]
    if not (isinstance(doc_expr, ast.Expr) and isinstance(doc_expr.value, ast.Constant) and isinstance(doc_expr.value.value, str)):
        return False  # no real docstring to extend — won't fabricate one from nothing

    start_idx = doc_expr.lineno - 1
    end_idx = doc_expr.end_lineno - 1
    indent = _indent_of(lines[start_idx])

    texts = texts or {}
    args_block = [f"{indent}Args:\n"] + [f"{indent}    {a}: {texts.get(a, _STUB_TEXT)}\n" for a in arg_names]

    if start_idx == end_idx:
        m = _DOCSTRING_QUOTE.match(lines[start_idx])
        if not m:
            return False
        quote, summary = m.group(2), m.group(3)
        new_lines = [f"{indent}{quote}{summary}\n", "\n", *args_block, f"{indent}{quote}\n"]
        lines[start_idx:start_idx + 1] = new_lines
        return True

    closing_line = lines[end_idx]
    m = _CLOSING_QUOTE_ONLY.match(closing_line)
    if m:
        new_lines = ["\n", *args_block, closing_line]
        lines[end_idx:end_idx + 1] = new_lines
        return True

    m2 = _CLOSING_QUOTE_TRAILING.match(closing_line)
    if not m2:
        return False
    trailing_text, quote = m2.group(1), m2.group(2)
    new_lines = [f"{trailing_text}\n", "\n", *args_block, f"{indent}{quote}\n"]
    lines[end_idx:end_idx + 1] = new_lines
    return True


def _char_offset(lines: list[str], lineno: int, byte_col: int) -> int:
    """Absolute character offset of an AST (lineno, col_offset) position;
    col_offset is in UTF-8 bytes, so a non-ASCII line needs converting."""
    line = lines[lineno - 1]
    col = len(line.encode("utf-8")[:byte_col].decode("utf-8", errors="ignore"))
    return sum(len(l) for l in lines[: lineno - 1]) + col


def _imports_optional(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ImportFrom) and node.module == "typing"
        and any(alias.name == "Optional" and alias.asname is None for alias in node.names)
        for node in ast.walk(tree)
    )


def _nullable_target(annotation: ast.expr) -> ast.expr:
    """The part of the annotation to make nullable: the first element of
    `Annotated[T, ...]`, otherwise the whole annotation."""
    if isinstance(annotation, ast.Subscript) and _annotation_base_name(annotation.value) == "Annotated":
        sl = annotation.slice
        return sl.elts[0] if isinstance(sl, ast.Tuple) else sl
    return annotation


_OFFICIAL_SDK_IMPORT = re.compile(r"^\s*(?:from|import)\s+mcp\.server\.(?:fastmcp|mcpserver)\b", re.M)
_STANDALONE_FASTMCP_IMPORT = re.compile(r"^\s*(?:from|import)\s+fastmcp\b", re.M)
_JSON_TEXT = re.compile(r"\bjson\b", re.I)


def _uses_official_sdk(root: Path, source: str) -> bool:
    """The official SDK (mcp.server.fastmcp / mcpserver) JSON-decodes a string
    argument whose annotation isn't exactly `str`; standalone fastmcp doesn't.
    The file's own import decides; a tools module with neither import (its
    register_*(mcp) gets the server passed in) goes by the repo."""
    if _OFFICIAL_SDK_IMPORT.search(source):
        return True
    if _STANDALONE_FASTMCP_IMPORT.search(source):
        return False
    return _repo_uses_official_sdk(root)


@functools.lru_cache(maxsize=32)
def _repo_uses_official_sdk(root: Path) -> bool:
    for f in root.rglob("*.py"):
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if _OFFICIAL_SDK_IMPORT.search(text):
            return True
    return False


def _says_json_text(text: str) -> bool:
    """JSON as the value itself, not a JSON file or a path to one."""
    return bool(_JSON_TEXT.search(text)) and not re.search(r"\.json\b|\bfiles?\b|\bpaths?\b", text, re.I)


def _takes_json_text(fn: ast.FunctionDef | ast.AsyncFunctionDef, arg: ast.arg) -> bool:
    """A `str` parameter documented as carrying JSON text: by its name, its
    docstring line, or a Field(description=...) in its annotation or default."""
    base = _nullable_target(arg.annotation)
    if not (isinstance(base, ast.Name) and base.id == "str"):
        return False
    if "json" in arg.arg.lower():
        return True
    doc = ast.get_docstring(fn) or ""
    entry = re.compile(rf"^\s*{re.escape(arg.arg)}\s*[(:]")  # the param's own Args:/Parameters: line
    if any(_says_json_text(line) for line in doc.splitlines() if entry.match(line)):
        return True
    for node in ast.walk(arg.annotation):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _says_json_text(node.value):
            return True
    return False


def _fix_none_defaults(
    source: str, tree: ast.Module, findings: list[ToolFinding], official_sdk: bool = False,
    skipped: list[str] | None = None,
) -> tuple[str, int]:
    flagged_lines = {t.line for t in findings if any(i.check == "none_default_type" for i in t.issues)}
    if not flagged_lines:
        return source, 0
    lines = source.splitlines(keepends=True)
    use_optional = _imports_optional(tree)
    spans: list[tuple[int, int]] = []
    for line in flagged_lines:
        fn = _find_function_at_line(tree, line)
        if fn is None:
            continue
        all_args = fn.args.args
        defaults_by_arg = dict(zip(all_args[len(all_args) - len(fn.args.defaults):], fn.args.defaults))
        for a in all_args:
            if a.arg in ("self", "cls"):
                continue
            if not (_is_none_default(defaults_by_arg.get(a)) and _annotation_rejects_none(a.annotation)):
                continue
            if official_sdk and _takes_json_text(fn, a):
                # `str | None` would make the SDK JSON-decode the value, so a
                # '{...}' or '[...]' string that works today would be rejected.
                if skipped is not None:
                    skipped.append(f"{fn.name}.{a.arg}")
                continue
            target = _nullable_target(a.annotation)
            start = _char_offset(lines, target.lineno, target.col_offset)
            end = _char_offset(lines, target.end_lineno, target.end_col_offset)
            spans.append((start, end))
    for start, end in sorted(set(spans), reverse=True):
        text = source[start:end]
        new = f"Optional[{text}]" if use_optional else f"{text} | None"
        source = source[:start] + new + source[end:]
    return source, len(set(spans))


def _missing_from_partial_docs(finding: ToolFinding) -> list[str]:
    """The params the analyzer named as undocumented on a partially
    documented tool. Read from its param_docs issue so this fix agrees with
    the analyzer on what counts (exclude_args, injected Context, Field docs)."""
    for issue in finding.issues:
        if issue.check != "param_docs":
            continue
        m = _PARTIAL_DOCS_MISSING.match(issue.message)
        if m:
            return [n.strip() for n in m.group(1).split(",") if n.strip()]
    return []


def _append_sphinx_fields(
    lines: list[str], start: int, end: int, arg_names: list[str], texts: dict[str, str],
) -> bool:
    """Extend one unambiguous field list, keeping continuations with their fields."""
    if not _CLOSING_QUOTE_ONLY.match(lines[end]):
        return False
    indent = _indent_of(lines[start])
    last = None
    for i in range(start + 1, end):
        line = lines[i]
        if not line.strip():
            continue
        if re.match(r":param\s", line.lstrip()):
            if _indent_of(line) != indent or not re.match(r":param\s+(?:[\w.]+\s+)?\w+:", line.strip()):
                return False
            last = i
        elif last is not None:
            if len(_indent_of(line)) > len(indent) or line.startswith(indent + ":type "):
                last = i
            elif lines[i - 1].strip() and not line.lstrip().startswith(":"):
                return False  # An unindented line may continue the description.
            else:
                break
    if last is None:
        return False
    if any(re.search(r":param\s", line) for line in lines[last + 1:end]):
        return False  # separate field lists
    lines[last + 1:last + 1] = [
        f"{indent}:param {name}: {texts.get(name, _STUB_TEXT)}\n" for name in arg_names
    ]
    return True


def _append_numpy_fields(
    lines: list[str], start: int, end: int, fn: ast.FunctionDef | ast.AsyncFunctionDef,
    arg_names: list[str], texts: dict[str, str],
) -> bool:
    if not _CLOSING_QUOTE_ONLY.match(lines[end]):
        return False
    headings = [
        i for i in range(start + 1, end - 1)
        if lines[i].strip() and _NUMPY_UNDERLINE.match(lines[i + 1].strip())
    ]
    params = [i for i in headings if lines[i].strip().lower() in _NUMPY_PARAM_HEADINGS]
    if len(params) != 1:
        return False
    heading = params[0]
    indent = _indent_of(lines[heading])
    boundary = next((i for i in headings if i > heading), end)
    insertion = boundary
    while insertion > heading + 2 and not lines[insertion - 1].strip():
        insertion -= 1
    section = "".join(lines[heading + 2:insertion])
    if any(re.search(rf"\b{re.escape(a)}\b", section) for a in arg_names):
        return False  # already mentioned in a form the analyzer can't parse, as in the Args: path
    arguments = [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]
    arguments.extend(arg for arg in (fn.args.vararg, fn.args.kwarg) if arg is not None)
    annotations = {arg.arg: ast.unparse(arg.annotation) for arg in arguments if arg.annotation}
    entries = []
    for name in arg_names:
        prefix = "*" if fn.args.vararg and name == fn.args.vararg.arg else ""
        if fn.args.kwarg and name == fn.args.kwarg.arg:
            prefix = "**"
        annotation = f" : {annotations[name]}" if name in annotations else ""
        entries.extend([
            f"{indent}{prefix}{name}{annotation}\n",
            f"{indent}    {texts.get(name, _STUB_TEXT)}\n",
        ])
    lines[insertion:insertion] = entries
    return True


def _append_to_args_section(
    lines: list[str], fn: ast.FunctionDef | ast.AsyncFunctionDef, arg_names: list[str],
    texts: dict[str, str] | None = None,
) -> bool:
    if not fn.body:
        return False
    doc_expr = fn.body[0]
    if not (isinstance(doc_expr, ast.Expr) and isinstance(doc_expr.value, ast.Constant) and isinstance(doc_expr.value.value, str)):
        return False
    start_idx = doc_expr.lineno - 1
    end_idx = doc_expr.end_lineno - 1
    docstring = doc_expr.value.value
    if _get_numpy_documented_params(docstring):
        if _get_sphinx_documented_params(docstring) or any(
            _ARGS_HEADING.match(line.strip()) for line in docstring.splitlines()
        ):
            return False
        return _append_numpy_fields(lines, start_idx, end_idx, fn, arg_names, texts or {})
    if _get_sphinx_documented_params(docstring):
        if any(_ARGS_HEADING.match(line.strip()) for line in docstring.splitlines()):
            return False
        return _append_sphinx_fields(lines, start_idx, end_idx, arg_names, texts or {})

    headings = [i for i in range(start_idx + 1, end_idx) if _GOOGLE_ARGS_HEADING.match(lines[i])]
    if len(headings) != 1:
        return False  # none, or two Args: sections — ambiguous, leave it to a human
    heading_idx = headings[0]
    heading_indent = len(_indent_of(lines[heading_idx]))

    # The section runs until a less-or-equally indented line or the closing
    # quote; a blank line only ends it when what follows is no longer indented
    # under the heading — the same boundary analyzer._get_docstring_sections uses.
    last_idx = heading_idx
    entry_indent = None
    for i in range(heading_idx + 1, end_idx + 1):
        line = lines[i]
        if not line.strip():
            continue
        if len(_indent_of(line)) <= heading_indent:
            break
        if '"""' in line or "'''" in line:
            return False  # an entry that closes the docstring on its own line — not safe to append after
        if entry_indent is None:
            entry_indent = _indent_of(line)
        last_idx = i
    if entry_indent is None:
        return False
    section = "".join(lines[heading_idx + 1:last_idx + 1])
    if any(re.search(rf"\b{re.escape(a)}\b", section) for a in arg_names):
        return False  # already mentioned in some form the analyzer can't parse — a human should merge it

    texts = texts or {}
    new_entries = [f"{entry_indent}{a}: {texts.get(a, _STUB_TEXT)}\n" for a in arg_names]
    lines[last_idx + 1:last_idx + 1] = new_entries
    return True


FIX_KINDS = ("none-default", "bare-except", "args-stub")


def plan_fixes(
    root: Path, report: Report, doc_stubs: bool = True, only: frozenset[str] | None = None,
    skipped: list[str] | None = None, drafter: Drafter | None = None,
) -> dict[str, tuple[str, str]]:
    """Compute the safe subset of fixes without writing anything. Returns
    {relative path: (original source, fixed source)} for each file that
    would change. ``doc_stubs=False`` leaves out the parameter entries, which
    are TODO placeholders a person still has to write. ``only`` limits the
    fixes to those kinds (see ``FIX_KINDS``), so one upstream PR can carry
    one kind of fix. Parameters left alone on purpose are appended to
    ``skipped`` as "file: function.param". A ``drafter`` (``--llm``) writes
    each parameter entry's text in place of the TODO placeholder."""
    kinds = frozenset(FIX_KINDS) if only is None else only
    doc_stubs = doc_stubs and "args-stub" in kinds
    planned: dict[str, tuple[str, str]] = {}

    by_file: dict[str, list[ToolFinding]] = {}
    for t in report.tools:
        by_file.setdefault(t.file, []).append(t)

    for rel_file, findings in by_file.items():
        path = root / rel_file
        if not path.exists() or path.suffix != ".py":
            continue
        try:
            original = path.read_text(encoding="utf-8")
            tree = parse_python(original, str(path))
        except (SyntaxError, UnicodeDecodeError):
            continue

        # Re-typing a None default only edits text inside the signature, so it
        # runs first; the docstring fixes below insert lines and re-parse.
        source = original
        if "none-default" in kinds:
            file_skipped: list[str] = []
            source, _ = _fix_none_defaults(
                original, tree, findings, official_sdk=_uses_official_sdk(root, original), skipped=file_skipped,
            )
            if skipped is not None:
                skipped.extend(f"{rel_file}: {name}" for name in file_skipped)
            tree = parse_python(source, str(path))

        if "bare-except" in kinds:
            source, _ = _fix_bare_except_in_source(source, tree)

        needs_docs = sorted(
            (t for t in findings if t.param_count > 0 and not t.has_docstring_params),
            key=lambda t: t.line,
            reverse=True,  # bottom-up, so inserting lines never shifts a function not yet fixed
        ) if doc_stubs else []
        if needs_docs:
            lines = source.splitlines(keepends=True)
            tree2 = parse_python(source, str(path))
            for t in needs_docs:
                fn = _find_function_at_line(tree2, t.line)
                if fn is None:
                    continue
                missing = _missing_from_partial_docs(t)
                arg_names = missing or _fully_undocumented_args(fn)
                if not arg_names:
                    continue
                insert = _append_to_args_section if missing else _apply_args_stub
                if not insert(list(lines), fn, arg_names):
                    continue  # this docstring won't take entries; don't spend model calls on it
                texts = _drafted_texts(drafter, fn, arg_names, source, tree2)
                if missing:
                    _append_to_args_section(lines, fn, missing, texts)
                else:
                    _apply_args_stub(lines, fn, arg_names, texts)
            source = "".join(lines)

        if source != original:
            parse_python(source, str(path))  # never hand back a file that no longer parses
            planned[rel_file] = (original, source)

    return planned


def _drafted_texts(
    drafter: Drafter | None, fn: ast.FunctionDef | ast.AsyncFunctionDef, arg_names: list[str],
    source: str, tree: ast.Module,
) -> dict[str, str]:
    if drafter is None:
        return {}
    texts = {}
    for name in arg_names:
        text = drafter.describe(fn, name, source, tree)
        if text:
            texts[name] = text
    return texts


def apply_fixes(
    root: Path, report: Report, only: frozenset[str] | None = None, skipped: list[str] | None = None,
    drafter: Drafter | None = None,
) -> list[str]:
    """Apply the safe subset of fixes in place. Returns the relative paths
    of files that were changed."""
    planned = plan_fixes(root, report, only=only, skipped=skipped, drafter=drafter)
    for rel_file, (_, fixed) in planned.items():
        path = root / rel_file
        # Reading turned every line ending into "\n". Write back the file's own,
        # or a one-line fix rewrites every line of a file that uses "\r\n".
        raw = path.read_bytes()
        if raw.count(b"\r\n") * 2 > raw.count(b"\n"):
            fixed = fixed.replace("\n", "\r\n")
        path.write_bytes(fixed.encode("utf-8"))
    return list(planned)
