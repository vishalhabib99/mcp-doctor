import json
from pathlib import Path
from textwrap import dedent

import pytest

from mcp_doctor.analyzer import analyze_repo
from mcp_doctor.report import render_json
from mcp_doctor.schema_diff import compute_schema_diff


def write(tmp_path: Path, name: str, content: str) -> Path:
    p = tmp_path / name
    p.parent.mkdir(exist_ok=True)
    p.write_text(dedent(content), encoding="utf-8")
    return p


def _baseline(tools: list[dict]) -> dict:
    return {"tools": tools}


def test_removed_tool_is_flagged(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def still_here(x: str) -> str:
            \"\"\"Still here.

            Args:
                x: a value.
            \"\"\"
            return x
        """)
    report = analyze_repo(tmp_path)
    baseline = _baseline([
        {"name": "still_here", "param_names": ["x"], "required_param_names": ["x"]},
        {"name": "gone_now", "param_names": ["y"], "required_param_names": ["y"]},
    ])

    changes = compute_schema_diff(baseline, report.tools)
    assert [c.change for c in changes] == ["tool_removed"]
    assert changes[0].tool == "gone_now"
    assert changes[0].severity == "error"


def test_removed_parameter_is_flagged(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def get_item(item_id: str) -> str:
            \"\"\"Gets an item.

            Args:
                item_id: the item id.
            \"\"\"
            return item_id
        """)
    report = analyze_repo(tmp_path)
    baseline = _baseline([
        {"name": "get_item", "param_names": ["item_id", "region"], "required_param_names": ["item_id", "region"]},
    ])

    changes = compute_schema_diff(baseline, report.tools)
    assert len(changes) == 1
    assert changes[0].change == "param_removed"
    assert "region" in changes[0].detail


def test_newly_required_parameter_is_flagged(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def get_item(item_id: str, region: str) -> str:
            \"\"\"Gets an item.

            Args:
                item_id: the item id.
                region: the region.
            \"\"\"
            return item_id
        """)
    report = analyze_repo(tmp_path)
    # region existed in the baseline but was optional there.
    baseline = _baseline([
        {"name": "get_item", "param_names": ["item_id", "region"], "required_param_names": ["item_id"]},
    ])

    changes = compute_schema_diff(baseline, report.tools)
    assert len(changes) == 1
    assert changes[0].change == "param_newly_required"
    assert "region" in changes[0].detail


def test_new_optional_parameter_is_not_flagged(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def get_item(item_id: str, verbose: bool = False) -> str:
            \"\"\"Gets an item.

            Args:
                item_id: the item id.
                verbose: whether to include extra detail.
            \"\"\"
            return item_id
        """)
    report = analyze_repo(tmp_path)
    baseline = _baseline([
        {"name": "get_item", "param_names": ["item_id"], "required_param_names": ["item_id"]},
    ])

    changes = compute_schema_diff(baseline, report.tools)
    assert changes == []


def test_new_tool_is_not_flagged(tmp_path):
    # A tool present now but absent from the baseline is a new capability,
    # not a breaking change — nothing an old caller relied on stopped
    # working.
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def brand_new(x: str) -> str:
            \"\"\"Brand new.

            Args:
                x: a value.
            \"\"\"
            return x
        """)
    report = analyze_repo(tmp_path)
    baseline = _baseline([])

    changes = compute_schema_diff(baseline, report.tools)
    assert changes == []


def test_cross_style_baseline_is_not_a_false_positive(tmp_path):
    # Reported by Edward Izgorodin (modelcontextprotocol/modelcontextprotocol
    # discussion #3322): a baseline captured from a FastMCP-decorated
    # function, diffed against a current run captured from the raw
    # Tool(inputSchema=...) constructor style, must not report the shared
    # required 'key' param as removed just because the two styles are
    # resolved through different code paths.
    write(tmp_path, "server.py", """
        from mcp.types import Tool
        lookup_tool = Tool(
            name="lookup",
            description="Look up a synthetic value.",
            inputSchema={
                "type": "object",
                "properties": {"key": {"type": "string", "description": "Key to look up."}},
                "required": ["key"],
            },
        )
        """)
    report = analyze_repo(tmp_path)
    baseline = _baseline([
        {"name": "lookup", "param_names": ["key"], "required_param_names": ["key"]},
    ])

    assert compute_schema_diff(baseline, report.tools) == []


def test_raw_schema_tool_catches_a_real_removed_parameter(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.types import Tool
        lookup_tool = Tool(
            name="lookup",
            description="Look up a synthetic value.",
            inputSchema={
                "type": "object",
                "properties": {"key": {"type": "string", "description": "Key to look up."}},
                "required": ["key"],
            },
        )
        """)
    report = analyze_repo(tmp_path)
    baseline = _baseline([
        {"name": "lookup", "param_names": ["key", "region"], "required_param_names": ["key", "region"]},
    ])

    changes = compute_schema_diff(baseline, report.tools)
    assert len(changes) == 1
    assert changes[0].change == "param_removed"
    assert "region" in changes[0].detail


def test_raw_schema_tool_with_unresolvable_property_stays_a_no_op(tmp_path):
    # A dynamic property key (not a string literal) can't be attributed a
    # name, so param_names would be incomplete — required_param_names must
    # be dropped too rather than risk misreading a still-present property as
    # newly required.
    write(tmp_path, "server.py", """
        from mcp.types import Tool
        _extra_key = "extra"
        lookup_tool = Tool(
            name="lookup",
            description="Look up a synthetic value.",
            inputSchema={
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "Key to look up."},
                    _extra_key: {"type": "string"},
                },
                "required": ["key"],
            },
        )
        """)
    report = analyze_repo(tmp_path)
    baseline = _baseline([
        {"name": "lookup", "param_names": ["key"], "required_param_names": ["key"]},
    ])

    assert compute_schema_diff(baseline, report.tools) == []


def test_complete_baseline_vs_incomplete_current_is_not_a_false_positive(tmp_path):
    # Reported by Edward Izgorodin (modelcontextprotocol/modelcontextprotocol
    # discussion #3322) after the first fix above shipped: a baseline
    # captured when every property name *was* resolvable (both "key" and
    # "extra" present) diffed against a current run where "extra" is a
    # dynamic dict key must not report "extra" as removed just because the
    # current run's param_names is a known-incomplete subset.
    write(tmp_path, "server.py", """
        from mcp.types import Tool
        _extra_key = "extra"
        lookup_tool = Tool(
            name="lookup",
            description="Look up a synthetic value.",
            inputSchema={
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "Key to look up."},
                    _extra_key: {"type": "string", "description": "Extra key to look up."},
                },
                "required": ["key", "extra"],
            },
        )
        """)
    report = analyze_repo(tmp_path)
    assert report.tools[0].param_names_complete is False
    baseline = _baseline([
        {"name": "lookup", "param_names": ["key", "extra"], "required_param_names": ["key", "extra"]},
    ])

    assert compute_schema_diff(baseline, report.tools) == []


def test_decorator_style_removal_still_caught_after_completeness_gating(tmp_path):
    # The new param_names_complete gate only applies to the *current* run
    # (decorator/class-based tools always resolve every arg, so it's always
    # True there) — a real removed parameter must still be caught, and a
    # baseline dict predating this field (no "param_names_complete" key at
    # all) must not disable that detection.
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def get_item() -> str:
            \"\"\"Gets an item.\"\"\"
            return "x"
        """)
    report = analyze_repo(tmp_path)
    baseline = _baseline([
        {"name": "get_item", "param_names": ["item_id"], "required_param_names": ["item_id"]},
    ])

    changes = compute_schema_diff(baseline, report.tools)
    assert len(changes) == 1
    assert changes[0].change == "param_removed"


def test_identical_schema_produces_no_changes(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def get_item(item_id: str) -> str:
            \"\"\"Gets an item.

            Args:
                item_id: the item id.
            \"\"\"
            return item_id
        """)
    report = analyze_repo(tmp_path)
    baseline = _baseline([
        {"name": "get_item", "param_names": ["item_id"], "required_param_names": ["item_id"]},
    ])

    assert compute_schema_diff(baseline, report.tools) == []


def _snapshot(tmp_path, analyze_repo, render_json):
    import json as _json
    return _json.loads(render_json(analyze_repo(tmp_path)))


def test_ts_and_go_breaking_changes_are_caught(tmp_path):
    import pytest

    from mcp_doctor.analyzer import analyze_repo
    from mcp_doctor.report import render_json
    from mcp_doctor.ts_analyzer import TS_AVAILABLE

    if not TS_AVAILABLE:
        pytest.skip("tree_sitter not installed")
    ts = tmp_path / "server.ts"
    go = tmp_path / "main.go"
    ts.write_text('server.registerTool("search", { description: "Search the index", inputSchema: '
                  '{ q: z.string().describe("query"), limit: z.number().optional().describe("max") } }, async () => ({ content: [] }));\n')
    go.write_text('package main\nfunc main() {\n  s.AddTool(mcp.NewTool("echo", mcp.WithDescription("Echo text back"), '
                  'mcp.WithString("text", mcp.Required(), mcp.Description("t")), mcp.WithString("lang", mcp.Description("l"))), h)\n}\n')
    baseline = _snapshot(tmp_path, analyze_repo, render_json)
    assert compute_schema_diff(baseline, analyze_repo(tmp_path).tools) == []

    # limit becomes required, q is removed; Go: lang becomes required
    ts.write_text('server.registerTool("search", { description: "Search the index", inputSchema: '
                  '{ limit: z.number().describe("max") } }, async () => ({ content: [] }));\n')
    go.write_text(go.read_text().replace('mcp.WithString("lang", mcp.Description("l"))', 'mcp.WithString("lang", mcp.Required(), mcp.Description("l"))'))
    changes = {(c.tool, c.change, c.detail.split("'")[1]) for c in compute_schema_diff(baseline, analyze_repo(tmp_path).tools)}
    assert changes == {
        ("search", "param_removed", "q"),
        ("search", "param_newly_required", "limit"),
        ("echo", "param_newly_required", "lang"),
    }


def test_baseline_from_before_ts_go_tracking_is_not_compared(tmp_path):
    from mcp_doctor.analyzer import analyze_repo

    (tmp_path / "server.ts").write_text('server.registerTool("search", { description: "Search the index", inputSchema: '
                                        '{ q: z.string().describe("query") } }, async () => ({ content: [] }));\n')
    legacy = {"tools": [{"name": "search", "file": "server.ts", "param_names": [], "required_param_names": []}]}
    assert compute_schema_diff(legacy, analyze_repo(tmp_path).tools) == []


def _types_diff(tmp_path, baseline_type, current_type):
    """Both sides go through the analyzer and the saved --json report."""
    reports = []
    for folder, annotation in (("old", baseline_type), ("new", current_type)):
        write(tmp_path, f"{folder}/server.py", f"""
            import typing
            from typing import Annotated, Any, Dict, List, Literal, Optional, Union
            from mcp.server.fastmcp import FastMCP
            mcp = FastMCP("x")

            @mcp.tool()
            def get_item(value: {annotation}) -> str:
                \"\"\"Gets an item.\"\"\"
                return ""
            """)
        reports.append(analyze_repo(tmp_path / folder))
    return compute_schema_diff(json.loads(render_json(reports[0])), reports[1].tools)


@pytest.mark.parametrize("old, new", [
    ("int", "str"),
    ("str", "int"),
    ("float", "int"),
    ("int | None", "int"),
    ("Optional[str]", "Optional[int]"),
    ("Union[int, str]", "int"),
    ("list[int]", "list[str]"),
    ("list[int]", "int"),
    ("Dict[str, int]", "dict[str, str]"),
    ("Annotated[int, 'the id']", "Annotated[str, 'the id']"),
    ("Literal['a', 'b']", "int"),
    ("'int'", "str"),
])
def test_changed_type_is_flagged(tmp_path, old, new):
    [change] = _types_diff(tmp_path, old, new)
    assert (change.tool, change.change, change.severity) == ("get_item", "param_type_changed", "error")
    assert "'value'" in change.detail


@pytest.mark.parametrize("old, new", [
    # Wider, or the same type written differently.
    ("int", "int | None"),
    ("int", "Union[str, int]"),
    ("int", "float"),
    ("int", "Any"),
    ("list[int]", "list[int | None]"),
    ("Literal['a']", "str"),
    ("Optional[int]", "None | int"),
    ("List[str]", "list[str]"),
    ("typing.Optional[int]", "'int | None'"),
    ("Annotated[int, 'the id']", "int"),
    # Can't be told from the source alone.
    ("int", "ItemId"),
    ("ItemId", "str"),
    ("list[ItemId]", "list[str]"),
    ("str", "Literal['a', 'b']"),
    ("list", "list[int]"),
])
def test_wider_or_unresolved_type_is_not_flagged(tmp_path, old, new):
    assert _types_diff(tmp_path, old, new) == []


def test_untyped_parameter_and_old_baseline_have_no_type_change(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def get_item(item_id: str, region) -> str:
            \"\"\"Gets an item.\"\"\"
            return item_id
        """)
    report = analyze_repo(tmp_path)
    tool = {"name": "get_item", "param_names": ["item_id", "region"], "required_param_names": ["item_id", "region"]}
    assert compute_schema_diff(_baseline([tool]), report.tools) == []
    assert compute_schema_diff(_baseline([{**tool, "param_types": {"region": "int"}}]), report.tools) == []


def test_types_are_compared_between_a_raw_schema_and_a_signature(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.types import Tool

        TOOLS = [Tool(name="get_item", description="Gets an item.", inputSchema={
            "type": "object",
            "properties": {"item_id": {"type": "integer"}, "tag": {"type": ["string", "null"]}, "mode": {"enum": ["a"]}},
            "required": ["item_id"],
        })]
        """)
    report = analyze_repo(tmp_path)
    baseline = _baseline([{
        "name": "get_item", "param_names": ["item_id", "tag", "mode"], "required_param_names": ["item_id"],
        "param_types": {"item_id": "str", "tag": "str", "mode": "int"},
    }])
    [change] = compute_schema_diff(baseline, report.tools)
    assert change.change == "param_type_changed"
    assert "'item_id' was `str` in the baseline and is `int` now" in change.detail


def test_diff_against_help_names_every_language_it_compares(capsys):
    from mcp_doctor.cli import main

    with pytest.raises(SystemExit):
        main(["--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "Python tools only" not in text
    option_help = text.split("Compare this run's tool signatures")[1].split("--fail-on-breaking-change")[0]
    for language in ("Python", "TypeScript", "Go", "Rust"):
        assert language in option_help


def test_removed_parameter_is_flagged_for_a_rust_tool(tmp_path):
    pytest.importorskip("tree_sitter_rust")
    write(tmp_path, "Cargo.toml", '[package]\nname = "srv"\n\n[dependencies]\nrmcp = "0.8"\n')
    write(tmp_path, "src/main.rs", """
        #[derive(Deserialize, JsonSchema)]
        pub struct SumRequest {
            pub a: i32,
            pub b: i32,
        }

        #[tool_router]
        impl Calculator {
            #[tool(description = "Add two numbers")]
            async fn add(&self, Parameters(r): Parameters<SumRequest>) -> String { String::new() }
        }
        """)
    baseline = _baseline([
        {"name": "add", "param_names": ["a", "b", "c"], "required_param_names": ["a", "b", "c"],
         "params_tracked": True},
    ])
    report = analyze_repo(tmp_path)
    changes = compute_schema_diff(baseline, report.tools)
    assert [c.change for c in changes] == ["param_removed"]
    assert "'c'" in changes[0].detail or " c" in changes[0].detail
