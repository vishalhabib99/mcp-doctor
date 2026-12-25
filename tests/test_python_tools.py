"""The weekly recheck of the /python-tools/ page. No test here installs anything."""

import html
import importlib.util
import re
from pathlib import Path

import pytest

FOLDER = Path(__file__).resolve().parent.parent / "leaderboard" / "python-tools"
spec = importlib.util.spec_from_file_location("python_tools_run", FOLDER / "run.py")
tools = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tools)

CRASH = "Traceback (most recent call last):\n  File \"x.py\", line 1\nModuleNotFoundError: No module named 'click'\n"


def test_checks_exactly_what_the_page_says():
    page = html.unescape(re.sub(r"<[^>]+>", "", (FOLDER / "index.html").read_text(encoding="utf-8")))
    commands = {line.strip() for line in page.splitlines() if line.strip().startswith("uv tool install")}
    assert commands == {t["fix"] for t in tools.TOOLS}
    assert [t["name"] for t in tools.TOOLS if t["error"] not in page] == []


@pytest.mark.parametrize("code, output, expected", [
    (0, "anything", "starts"),
    (1, "usage: atvremote [-h]\n", "starts"),  # prints its help, then exits with 1
    (1, CRASH, "crashes"),
    (1, "usage: x\n" + CRASH, "crashes"),
    (1, "error: Failed to build `textual-speedups==0.2.1`\n", "crashes"),
    (1, "Traceback (most recent call last):\n  File \"getpass.py\", line 1\nEOFError\n", "starts"),  # asks for an API key
    (None, "", "unknown"),
    (2, "error: Failed to fetch: `https://pypi.org/simple/hug/`\n", "unknown"),
    (2, "error: Request failed\n  cause: error sending request for url\n", "unknown"),
])
def test_judge(code, output, expected):
    assert tools.judge(code, output) == expected


@pytest.mark.parametrize("fresh, fixed, expected", [
    ("crashes", "starts", tools.WORKS),
    ("starts", "starts", tools.STARTS),
    ("crashes", "crashes", tools.FIX_FAILS),
    ("crashes", "unknown", tools.UNKNOWN),
    ("unknown", "starts", tools.UNKNOWN),
])
def test_verdict(fresh, fixed, expected):
    assert tools.verdict(fresh, fixed) == expected


def test_verdict_when_a_system_library_hides_the_crash():
    assert tools.verdict("starts", "starts", hidden=True) == tools.HIDDEN
    assert tools.verdict("starts", "crashes", hidden=True) == tools.FIX_FAILS
    assert tools.verdict("crashes", "starts", hidden=True) == tools.WORKS


def test_last_error_skips_hints_and_control_characters():
    assert tools.last_error(CRASH + "- couldn't import something\n") == "ModuleNotFoundError: No module named 'click'"
    assert tools.last_error("error: too new\nError: command failed", "too new") == "error: too new"
    assert "\x1b" not in tools.last_error("\x1b[31mboom\x1b[0m")


def scripted(monkeypatch, *results):
    """check() on the first tool, with these results for its commands in order."""
    left = list(results)
    monkeypatch.setattr(tools, "run", lambda command, env, cwd: left.pop(0))
    return tools.check(tools.TOOLS[0], "/pythons")


def test_check_fix_works(monkeypatch):
    row = scripted(monkeypatch, (1, "ModuleNotFoundError: No module named 'distutils'"), (0, ""), (0, "usage: thefuck"),
                   (0, "thefuck v3.32\n- thefuck\n"))
    assert (row["verdict"], row["version"], row["fresh"]["same_error"]) == (tools.WORKS, "3.32", True)


def test_every_command_gets_the_python_that_crashed(monkeypatch):
    seen = []
    monkeypatch.setattr(tools, "run", lambda command, env, cwd: seen.append(env["UV_PYTHON"]) or (0, ""))
    tools.check(tools.TOOLS[1], "/pythons")
    assert set(seen) == {tools.PYTHON}


def test_check_failed_install_is_the_fix_failing_unless_it_was_the_network(monkeypatch):
    crash = (1, "ModuleNotFoundError: No module named 'distutils'")
    assert scripted(monkeypatch, crash, (1, "error: No solution found"), (0, ""))["verdict"] == tools.FIX_FAILS
    assert scripted(monkeypatch, crash, (1, "error: Failed to fetch: `x`"), (0, ""))["verdict"] == tools.UNKNOWN


def test_table_keeps_a_tools_output_inside_its_cell():
    row = {"name": "x", "version": None, "verdict": tools.FIX_FAILS,
           "fresh": {"result": "crashes", "code": 1, "error": "a | b `c`", "same_error": False},
           "fixed": {"result": "crashes", "code": 1, "error": "d"}}
    line = tools.table([row], "today").splitlines()[-1]
    assert line.count("|") == 5 and "`a / b 'c'`" in line and "not the error on the page" in line
