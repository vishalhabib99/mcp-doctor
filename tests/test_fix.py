from pathlib import Path
from textwrap import dedent

import pytest

from mcp_doctor.analyzer import analyze_repo
from mcp_doctor.fix import apply_fixes


def write(tmp_path: Path, name: str, content: str) -> Path:
    p = tmp_path / name
    p.write_text(dedent(content), encoding="utf-8")
    return p


def test_fixes_bare_except(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def run() -> str:
            \"\"\"Run the thing.\"\"\"
            try:
                return "ok"
            except:
                return "fail"
        """)

    report = analyze_repo(tmp_path)
    changed = apply_fixes(tmp_path, report)
    assert changed == ["server.py"]

    fixed_source = (tmp_path / "server.py").read_text(encoding="utf-8")
    assert "except Exception:" in fixed_source
    assert "except:" not in fixed_source

    after = analyze_repo(tmp_path)
    assert after.tools[0].has_bare_except is False


def test_stubs_args_for_single_line_docstring(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def get_forecast(city: str, days: int) -> str:
            \"\"\"Get a weather forecast.\"\"\"
            return f"{city} {days}"
        """)

    report = analyze_repo(tmp_path)
    assert report.tools[0].has_docstring_params is False

    changed = apply_fixes(tmp_path, report)
    assert changed == ["server.py"]

    fixed_source = (tmp_path / "server.py").read_text(encoding="utf-8")
    assert "Args:" in fixed_source
    assert "city: TODO: describe this parameter." in fixed_source
    assert "days: TODO: describe this parameter." in fixed_source
    assert "Get a weather forecast." in fixed_source  # summary preserved

    after = analyze_repo(tmp_path)
    assert after.tools[0].has_docstring_params is True


def test_stubs_args_for_multiline_docstring(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def get_forecast(city: str) -> str:
            \"\"\"Get a weather forecast.

            More detail on the second line.
            \"\"\"
            return city
        """)

    report = analyze_repo(tmp_path)
    changed = apply_fixes(tmp_path, report)
    assert changed == ["server.py"]

    fixed_source = (tmp_path / "server.py").read_text(encoding="utf-8")
    assert "More detail on the second line." in fixed_source
    assert "Args:" in fixed_source
    assert "city: TODO: describe this parameter." in fixed_source

    after = analyze_repo(tmp_path)
    assert after.tools[0].has_docstring_params is True
    # source stays valid Python after the fix
    compile(fixed_source, "server.py", "exec")


def test_does_not_fabricate_a_description(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def run(x: str) -> str:
            return x
        """)

    report = analyze_repo(tmp_path)
    original = (tmp_path / "server.py").read_text(encoding="utf-8")
    changed = apply_fixes(tmp_path, report)

    assert changed == []
    assert (tmp_path / "server.py").read_text(encoding="utf-8") == original


def test_partial_args_section_ending_at_closing_quote(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def run(city: str, days: int) -> str:
            \"\"\"Run the thing.

            Args:
                city: The city name.
            \"\"\"
            return f"{city} {days}"
        """)

    changed = apply_fixes(tmp_path, analyze_repo(tmp_path))
    assert changed == ["server.py"]
    assert (
        "        city: The city name.\n"
        "        days: TODO: describe this parameter.\n"
        '    \"\"\"\n'
    ) in (tmp_path / "server.py").read_text(encoding="utf-8")


def test_args_entry_that_closes_docstring_left_alone(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def run(city: str, days: int) -> str:
            \"\"\"Run the thing.

            Args:
                city: The city name.\"\"\"
            return f"{city} {days}"
        """)

    original = (tmp_path / "server.py").read_text(encoding="utf-8")
    assert apply_fixes(tmp_path, analyze_repo(tmp_path)) == []
    assert (tmp_path / "server.py").read_text(encoding="utf-8") == original


def test_fix_flag_improves_score_via_cli():
    import subprocess
    import sys
    import shutil
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        write(tmp_path, "server.py", """
            from mcp.server.fastmcp import FastMCP
            mcp = FastMCP("x")

            @mcp.tool()
            def run(city: str) -> str:
                \"\"\"Run the thing.\"\"\"
                try:
                    return city
                except:
                    return ""
            """)

        before = subprocess.run(
            [sys.executable, "-m", "mcp_doctor.cli", str(tmp_path), "--json"],
            capture_output=True, text=True,
        )
        after = subprocess.run(
            [sys.executable, "-m", "mcp_doctor.cli", str(tmp_path), "--fix", "--json"],
            capture_output=True, text=True,
        )

        import json
        before_pct = json.loads(before.stdout)["percent"]
        after_pct = json.loads(after.stdout)["percent"]
        assert after_pct > before_pct
        assert "Fixed 1 file(s)" in after.stderr


def test_no_args_stub_when_numpy_or_sphinx_docs_exist(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def get_forecast(city: str) -> str:
            \"\"\"Get a weather forecast.

            Parameters
            ----------
            city : str
                The city name.
            \"\"\"
            return city

        @mcp.tool()
        def get_alerts(region: str) -> str:
            \"\"\"Get weather alerts.

            :param region: the region code
            \"\"\"
            return region
        """)

    report = analyze_repo(tmp_path)
    apply_fixes(tmp_path, report)
    assert "TODO: describe this parameter" not in (tmp_path / "server.py").read_text(encoding="utf-8")


def test_none_default_retyped_as_nullable(tmp_path):
    # The telegram-mcp / davinci-resolve-mcp shape: `str = None` advertises
    # {"type": "string", "default": null}, so an explicit null fails validation.
    write(tmp_path, "server.py", """
        from typing import Annotated, Any, Dict
        from pydantic import Field
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def search(
            query: Annotated[str, Field(description="Query.")] = None,
            tags: list[str] = Field(default=None, description="Tags."),
            overrides: Dict[str, Any] = None,
            limit: int = 10,
            ok: str | None = None,
        ) -> str:
            \"\"\"Search things.\"\"\"
            try:
                return query or ""
            except ValueError as e:
                return str(e)
        """)

    changed = apply_fixes(tmp_path, analyze_repo(tmp_path))
    assert changed == ["server.py"]

    fixed = (tmp_path / "server.py").read_text(encoding="utf-8")
    assert 'query: Annotated[str | None, Field(description="Query.")] = None' in fixed
    assert "tags: list[str] | None = Field(default=None" in fixed
    assert "overrides: Dict[str, Any] | None = None" in fixed
    assert "limit: int = 10" in fixed
    assert "ok: str | None = None" in fixed

    after = analyze_repo(tmp_path).tools[0]
    assert not any(i.check == "none_default_type" for i in after.issues)


def test_none_default_on_repo_model_retyped_as_nullable(tmp_path):
    # Bug #112, the RollingGo shape: a pydantic model param inside Annotated.
    write(tmp_path, "server.py", """
        from typing import Annotated
        from pydantic import BaseModel, Field
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        class DateParam(BaseModel):
            check_in: str

        @mcp.tool()
        def detail(
            dateParam: Annotated[
                DateParam,
                Field(description="Dates."),
            ] = None,
        ) -> str:
            \"\"\"Hotel detail.\"\"\"
            try:
                return ""
            except ValueError as e:
                return str(e)
        """)

    assert apply_fixes(tmp_path, analyze_repo(tmp_path)) == ["server.py"]
    assert "DateParam | None,\n" in (tmp_path / "server.py").read_text(encoding="utf-8")
    after = analyze_repo(tmp_path).tools[0]
    assert not any(i.check == "none_default_type" for i in after.issues)


def test_none_default_matches_file_optional_style(tmp_path):
    write(tmp_path, "server.py", """
        from typing import Optional
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def run(name: str = None, other: Optional[int] = None) -> str:
            \"\"\"Run the thing.

            Args:
                name: Name.
                other: Other.
            \"\"\"
            try:
                return name or ""
            except ValueError as e:
                return str(e)
        """)

    apply_fixes(tmp_path, analyze_repo(tmp_path))
    fixed = (tmp_path / "server.py").read_text(encoding="utf-8")
    assert "name: Optional[str] = None" in fixed
    assert "other: Optional[int] = None" in fixed


def test_none_default_fix_leaves_non_tool_functions_alone(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        def helper(name: str = None) -> str:
            return name or ""

        @mcp.tool()
        def run(city: str) -> str:
            \"\"\"Run the thing.

            Args:
                city: City name.
            \"\"\"
            try:
                return helper(city)
            except ValueError as e:
                return str(e)
        """)

    original = (tmp_path / "server.py").read_text(encoding="utf-8")
    assert apply_fixes(tmp_path, analyze_repo(tmp_path)) == []
    assert (tmp_path / "server.py").read_text(encoding="utf-8") == original


def test_none_default_fix_handles_non_ascii_before_annotation(tmp_path):
    # AST col_offset is in UTF-8 bytes; a non-ASCII character earlier on the
    # line would shift a naive character-based splice.
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def run(café: str = None) -> str:
            \"\"\"Run the thing.

            Args:
                café: Café name.
            \"\"\"
            try:
                return café or ""
            except ValueError as e:
                return str(e)
        """)

    apply_fixes(tmp_path, analyze_repo(tmp_path))
    assert "def run(café: str | None = None) -> str:" in (tmp_path / "server.py").read_text(encoding="utf-8")


def test_partial_args_section_gets_missing_entries(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import Context, FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def run(city: str, days: int, units: str, ctx: Context) -> str:
            \"\"\"Get the forecast.

            Args:
                city: City name, e.g. "Paris".
                    Continued on a second line.

            Returns:
                The forecast.
            \"\"\"
            try:
                return city
            except ValueError as e:
                return str(e)
        """)

    changed = apply_fixes(tmp_path, analyze_repo(tmp_path))
    assert changed == ["server.py"]

    fixed = (tmp_path / "server.py").read_text(encoding="utf-8")
    assert (
        "            Continued on a second line.\n"
        "        days: TODO: describe this parameter.\n"
        "        units: TODO: describe this parameter.\n"
        "\n"
        "    Returns:"
    ) in fixed
    assert "ctx: TODO" not in fixed  # injected by FastMCP, never in the schema

    after = analyze_repo(tmp_path).tools[0]
    assert not any(i.check == "param_docs" for i in after.issues)


def test_partial_sphinx_docs_preserve_fields_and_continuations(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def run(city: str, days: int) -> str:
            \"\"\"Get the forecast.

            :param city: City name.
                Include the country if needed.
            :type city: str
            :returns: The forecast.
            \"\"\"
            return city
        """)

    path = tmp_path / "server.py"
    original = path.read_text(encoding="utf-8")
    assert apply_fixes(tmp_path, analyze_repo(tmp_path)) == ["server.py"]
    assert path.read_text(encoding="utf-8") == original.replace(
        "    :returns:", "    :param days: TODO: describe this parameter.\n    :returns:"
    )
    after = analyze_repo(tmp_path)
    assert not any(i.check == "param_docs" for i in after.tools[0].issues)
    assert apply_fixes(tmp_path, after) == []


def test_partial_sphinx_docs_add_multiple_entries(tmp_path):
    path = write(tmp_path, "server.py", '''
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def run(city: str, days: int, units: str) -> str:
            """Get the forecast.

            :param str city: City name.
            """
            return city
        ''')
    assert apply_fixes(tmp_path, analyze_repo(tmp_path)) == ["server.py"]
    assert (
        "    :param str city: City name.\n"
        "    :param days: TODO: describe this parameter.\n"
        "    :param units: TODO: describe this parameter.\n"
    ) in path.read_text(encoding="utf-8")


def test_partial_sphinx_docs_skip_mixed_or_ambiguous_layouts(tmp_path):
    for extra in (
        "Args:\n    city: The city.",
        "Parameters\n----------\ncity : str",
        ":param days / units: Number and unit.",
        "    :param city: Nested example.",
        "and its country.\n:returns: x",
    ):
        server = write(tmp_path, "server.py", """
            from mcp.server.fastmcp import FastMCP
            mcp = FastMCP("x")

            @mcp.tool()
            def run(city: str, days: int, units: str) -> str:
                \"\"\"Get the forecast.

                :param city: City name
                EXTRA
                \"\"\"
                return city
            """)
        source = server.read_text(encoding="utf-8").replace("EXTRA", extra.replace("\n", "\n    "))
        server.write_text(source, encoding="utf-8")
        assert apply_fixes(tmp_path, analyze_repo(tmp_path)) == [], extra
        assert server.read_text(encoding="utf-8") == source


def test_diff_flag_prints_patch_and_changes_nothing(tmp_path):
    import subprocess
    import sys

    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def run(name: str = None) -> str:
            \"\"\"Run the thing.

            Args:
                name: Name.
            \"\"\"
            try:
                return name or ""
            except ValueError as e:
                return str(e)
        """)
    original = (tmp_path / "server.py").read_text(encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-m", "mcp_doctor.cli", str(tmp_path), "--diff"],
        capture_output=True, text=True,
    )
    assert result.returncode == 0
    assert "--- a/server.py" in result.stdout
    assert "+def run(name: str | None = None) -> str:" in result.stdout
    assert "1 file(s) would change." in result.stderr
    assert (tmp_path / "server.py").read_text(encoding="utf-8") == original


def test_partial_args_section_with_blank_lines_appends_after_last_entry(tmp_path):
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def run(city: str, units: str, days: int) -> str:
            \"\"\"Get the forecast.

            Args:
                city: City name.

                units: "metric" or "imperial".

            Returns:
                The forecast.
            \"\"\"
            try:
                return city
            except ValueError as e:
                return str(e)
        """)

    apply_fixes(tmp_path, analyze_repo(tmp_path))
    assert (
        '        units: "metric" or "imperial".\n'
        "        days: TODO: describe this parameter.\n"
        "\n"
        "    Returns:"
    ) in (tmp_path / "server.py").read_text(encoding="utf-8")


def test_param_mentioned_in_unparsed_form_is_not_duplicated(tmp_path):
    # sandraschi/inkscape-mcp documents some params as "color_from / color_to: ...",
    # which the analyzer can't parse; appending a stub would duplicate them.
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def animate(target_id: str, color_from: str = "", color_to: str = "") -> str:
            \"\"\"Animate an element.

            Args:
                target_id: Element to animate.
                color_from / color_to: animate_color endpoints.
            \"\"\"
            try:
                return target_id
            except ValueError as e:
                return str(e)
        """)

    original = (tmp_path / "server.py").read_text(encoding="utf-8")
    assert apply_fixes(tmp_path, analyze_repo(tmp_path)) == []
    assert (tmp_path / "server.py").read_text(encoding="utf-8") == original


MIXED_SERVER = """
    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("x")

    @mcp.tool()
    def run(name: str = None) -> str:
        \"\"\"Run the thing.\"\"\"
        try:
            return name or ""
        except:
            return "fail"
    """


def test_fix_only_none_default_leaves_other_kinds_alone(tmp_path):
    write(tmp_path, "server.py", MIXED_SERVER)
    changed = apply_fixes(tmp_path, analyze_repo(tmp_path), only=frozenset({"none-default"}))
    assert changed == ["server.py"]
    fixed = (tmp_path / "server.py").read_text(encoding="utf-8")
    assert "def run(name: str | None = None) -> str:" in fixed
    assert "except:" in fixed
    assert "TODO" not in fixed


def test_fix_only_args_stub_adds_only_stubs(tmp_path):
    write(tmp_path, "server.py", MIXED_SERVER)
    apply_fixes(tmp_path, analyze_repo(tmp_path), only=frozenset({"args-stub"}))
    fixed = (tmp_path / "server.py").read_text(encoding="utf-8")
    assert "name: TODO: describe this parameter." in fixed
    assert "def run(name: str = None) -> str:" in fixed
    assert "except:" in fixed


def test_fix_only_cli_diff_and_bad_kind(tmp_path):
    import subprocess
    import sys

    write(tmp_path, "server.py", MIXED_SERVER)
    cmd = [sys.executable, "-m", "mcp_doctor.cli", str(tmp_path)]
    result = subprocess.run(cmd + ["--diff", "--fix-only", "bare-except"], capture_output=True, text=True)
    assert result.returncode == 0
    assert "+    except Exception:" in result.stdout
    assert "| None" not in result.stdout and "TODO" not in result.stdout

    bad = subprocess.run(cmd + ["--diff", "--fix-only", "none-default,typo"], capture_output=True, text=True)
    assert bad.returncode == 2 and "typo" in bad.stderr
    alone = subprocess.run(cmd + ["--fix-only", "none-default"], capture_output=True, text=True)
    assert alone.returncode == 2 and "needs --fix or --diff" in alone.stderr


def test_official_sdk_json_text_param_is_left_alone(tmp_path):
    # Bug #108: on the official SDK, `str | None` makes the server JSON-decode
    # the argument, so a '{...}' value that works today would be rejected.
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def update_notes(session_id: str, title: str = None, strategy_codes: str = None, raw_json: str = None) -> str:
            \"\"\"Update notes.

            Args:
                session_id: Session.
                title: Short title.
                strategy_codes: JSON object string of code snapshots.
                raw_json: Raw payload.
            \"\"\"
            return session_id
        """)
    skipped = []
    apply_fixes(tmp_path, analyze_repo(tmp_path), only=frozenset({"none-default"}), skipped=skipped)
    fixed = (tmp_path / "server.py").read_text(encoding="utf-8")
    assert "title: str | None = None" in fixed
    assert "strategy_codes: str = None" in fixed
    assert "raw_json: str = None" in fixed
    assert skipped == ["server.py: update_notes.strategy_codes", "server.py: update_notes.raw_json"]


def test_standalone_fastmcp_json_text_param_is_still_fixed(tmp_path):
    # Standalone fastmcp doesn't pre-parse string arguments, so the fix is safe there.
    write(tmp_path, "server.py", """
        from fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def update_notes(strategy_codes: str = None) -> str:
            \"\"\"Update notes.

            Args:
                strategy_codes: JSON object string of code snapshots.
            \"\"\"
            return ""
        """)
    skipped = []
    apply_fixes(tmp_path, analyze_repo(tmp_path), only=frozenset({"none-default"}), skipped=skipped)
    assert "strategy_codes: str | None = None" in (tmp_path / "server.py").read_text(encoding="utf-8")
    assert skipped == []


def test_register_module_without_sdk_import_follows_repo_sdk(tmp_path):
    # A register_*(mcp) module has no SDK import; the repo's server file decides.
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        from tools import register
        mcp = FastMCP("x")
        register(mcp)
        """)
    write(tmp_path, "tools.py", """
        def register(mcp):
            @mcp.tool()
            def run(payload: str = None, limit: int = None) -> str:
                \"\"\"Run.

                Args:
                    payload: JSON array of steps.
                    limit: Max steps.
                \"\"\"
                return ""
        """)
    skipped = []
    apply_fixes(tmp_path, analyze_repo(tmp_path), only=frozenset({"none-default"}), skipped=skipped)
    fixed = (tmp_path / "tools.py").read_text(encoding="utf-8")
    assert "payload: str = None" in fixed and "limit: int | None = None" in fixed
    assert skipped == ["tools.py: run.payload"]


def test_official_sdk_json_file_path_is_still_fixed(tmp_path):
    # A path to a .json file is plain text; only JSON as the value is skipped.
    write(tmp_path, "server.py", """
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("x")

        @mcp.tool()
        def upload(file_path: str = None, output_path: str = None) -> str:
            \"\"\"Upload a collection.

            Args:
                file_path: absolute path to collection file (.zip or .json)
                output_path: Where to write the report.

            Returns:
                JSON (str) with the result: {"ok": bool, "output_path": "..."}
            \"\"\"
            return ""
        """)
    skipped = []
    apply_fixes(tmp_path, analyze_repo(tmp_path), only=frozenset({"none-default"}), skipped=skipped)
    fixed = (tmp_path / "server.py").read_text(encoding="utf-8")
    assert "file_path: str | None = None" in fixed and "output_path: str | None = None" in fixed
    assert skipped == []


ONE_FIX = """from mcp.server.fastmcp import FastMCP
mcp = FastMCP("x")

@mcp.tool()
def run(city: str = None) -> str:
    \"\"\"Get the weather \u2014 today only.

    Args:
        city: City name, such as \u6771\u4eac.
    \"\"\"
    return city
"""


def test_a_fix_changes_only_its_own_line_whatever_the_line_endings(tmp_path):
    # Every line of a "\r\n" file used to come back as "\n", so a one-line fix
    # was a whole-file diff. On Windows the reverse happened to "\n" files.
    for newline in ("\n", "\r\n"):
        path = tmp_path / "server.py"
        before = ONE_FIX.replace("\n", newline).encode("utf-8")
        path.write_bytes(before)
        assert apply_fixes(tmp_path, analyze_repo(tmp_path)) == ["server.py"]
        old, new = before.split(b"\n"), path.read_bytes().split(b"\n")
        assert len(old) == len(new)
        assert [i for i, (a, b) in enumerate(zip(old, new)) if a != b] == [4]


def test_a_file_that_is_not_utf8_is_left_alone(tmp_path):
    path = tmp_path / "server.py"
    before = b"# -*- coding: latin-1 -*-\n" + ONE_FIX.replace("\u2014", "\u00e9").replace("\u6771\u4eac", "X").encode("latin-1")
    path.write_bytes(before)
    apply_fixes(tmp_path, analyze_repo(tmp_path))
    assert path.read_bytes() == before


def test_partial_numpy_docs_preserve_sections_and_are_idempotent(tmp_path):
    path = write(tmp_path, "server.py", '''
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("weather")

        @mcp.tool()
        def run(city: str, days: int) -> str:
            """Get the forecast.

            Parameters
            ----------
            city : str
                City name.

            Returns
            -------
            str
                The forecast.
            """
            return city
        ''')
    original = path.read_text(encoding="utf-8")
    assert apply_fixes(tmp_path, analyze_repo(tmp_path)) == ["server.py"]
    assert path.read_text(encoding="utf-8") == original.replace(
        "        City name.\n",
        "        City name.\n    days : int\n        TODO: describe this parameter.\n",
    )
    report = analyze_repo(tmp_path)
    assert not any(issue.check == "param_docs" for issue in report.tools[0].issues)
    assert apply_fixes(tmp_path, report) == []


@pytest.mark.parametrize("entry", ["`days` : int", "**days** : int", "days / hours : int", "- days: how many"])
def test_numpy_docs_that_already_mention_the_name_are_left_alone(tmp_path, entry):
    path = write(tmp_path, "server.py", f'''
        from mcp.server.fastmcp import FastMCP
        mcp = FastMCP("weather")

        @mcp.tool()
        def run(city: str, days: int) -> str:
            """Get the forecast.

            Parameters
            ----------
            city : str
                City name.
            {entry}
            """
            return city
        ''')
    original = path.read_text(encoding="utf-8")
    apply_fixes(tmp_path, analyze_repo(tmp_path))
    assert path.read_text(encoding="utf-8") == original
