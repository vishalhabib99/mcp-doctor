import io
import json
import os
import re
import sys
import time

import pytest

from mcp_doctor import checkup, revive
from mcp_doctor.cli import main


def crash(line):
    return 1, f'Traceback (most recent call last):\n  File "x.py", line 1, in <module>\n{line}\n'


def missing(module):
    return crash(f"ModuleNotFoundError: No module named '{module}'")


BUILD = (1, "  cause: ModuleNotFoundError: No module named 'click'\nerror: Failed to build `tiktoken==0.7.0`\n")


@pytest.fixture
def world(monkeypatch):
    """A fake uvx. `answer(python minor, added packages)` is one --help run; BUILD fails the install before it."""
    calls = []

    def setup(answer, version="1.0", latest="1.0", commands=("t", "thefuck"), default=15, needs=None):
        def run(argv, timeout, extra=None):
            minor = re.search(r"--python 3\.(\d+)", " ".join(argv))
            minor = int(minor[1]) if minor else default
            result = answer(minor, [argv[i + 1] for i, a in enumerate(argv) if a == "--with"])
            if "--from" not in argv:
                return 0, f"minor={default}\n"
            if revive._ASK in argv:
                calls.append(argv)
                about = {"version": version, "commands": list(commands), "minor": minor}
                return result if "error: " in result[1] else (0, "Installed 3 packages\nmcp-doctor:" + json.dumps(about) + "\n")
            return result
        monkeypatch.setattr(revive, "_run", run)
        monkeypatch.setattr(revive, "_program", lambda name: name)
        # The real lookup, with only the network faked.
        body = json.dumps({"info": {"version": latest, "requires_python": needs}}).encode()
        monkeypatch.setattr(checkup.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(body))
        monkeypatch.setattr(checkup, "_uvx_package", lambda server, env: ("t", []))
        return calls
    return setup


def test_a_removed_module_goes_straight_to_the_last_python_that_had_it(world, capsys):
    calls = world(lambda minor, added: (0, "") if minor == 11 else missing("distutils.spawn"))
    assert main(["revive", "thefuck"]) == 0
    assert "uv tool install --python 3.11 thefuck" in capsys.readouterr().out and len(calls) == 2


def test_one_repair_can_uncover_the_next(world, capsys):
    def answer(minor, added):
        if minor > 12:
            return BUILD
        return (0, "") if added == ["setuptools<81"] else missing("pkg_resources")
    world(answer)
    assert main(["revive", "t"]) == 0
    out = capsys.readouterr().out
    assert "--python 3.12 --with " + ('"setuptools<81"' if os.name == "nt" else "'setuptools<81'") + " t\n" in out


@pytest.mark.parametrize("module, older", [("mcp.server.fastmcp", "mcp<2"), ("fastmcp.tools.tool", "fastmcp<4")])
def test_a_dependency_that_is_too_new_is_held_back(world, capsys, module, older):
    calls = world(lambda minor, added: (0, "") if added == [older] else missing(module))
    assert main(["revive", "t"]) == 0 and len(calls) == 2
    assert f"--with {revive._quote([older])} t\n" in capsys.readouterr().out


def test_a_tool_that_needs_the_new_version_keeps_its_own_crash(world, capsys):
    # It asks for mcp 2 but imports what mcp 2 removed, so mcp<2 can't be installed with it.
    conflict = (1, "error: No solution found when resolving tool dependencies\n  cause: Because t depends on mcp>=2\n")
    calls = world(lambda minor, added: conflict if added else missing("mcp.server.fastmcp"))
    assert main(["revive", "t"]) == 1 and len(calls) == 2
    assert "Not repaired: ModuleNotFoundError: No module named 'mcp.server.fastmcp'" in capsys.readouterr().out


def test_holding_a_dependency_back_is_tried_once(world):
    calls = world(lambda minor, added: missing("fastmcp.tools.tool"))
    assert main(["revive", "t"]) == 1 and len(calls) == 2


def test_an_unknown_module_is_never_installed_by_its_name(world, capsys):
    calls = world(lambda minor, added: missing("totally_unknown"))
    assert main(["revive", "t"]) == 1 and len(calls) == 1
    assert "Not repaired" in capsys.readouterr().out


def test_a_module_missing_while_building_is_not_added(world):
    calls = world(lambda minor, added: BUILD)
    assert main(["revive", "t"]) == 1
    assert len(calls) == 15 - revive.OLDEST + 1 and not any("--with" in c for c in calls)


def test_it_does_not_go_round_in_circles(world):
    calls = world(lambda minor, added: missing("click"))
    assert main(["revive", "t"]) == 1 and len(calls) == 2


def test_a_name_python_310_dropped_goes_to_39_with_a_warning(world, capsys):
    error = crash("ImportError: cannot import name 'MutableMapping' from 'collections' (/x/collections/__init__.py)")
    calls = world(lambda minor, added: (0, "") if minor == 9 else error)
    assert main(["revive", "t"]) == 0 and len(calls) == 2
    out = capsys.readouterr().out
    assert "--python 3.9 t" in out and "Python 3.9 no longer gets security fixes" in out


FUTURE = (1, '  File "ranger", line 28\nSyntaxError: from __future__ imports must occur at the beginning of the file\n')


def test_a_script_only_uvx_breaks_is_checked_installed(world, monkeypatch, capsys):
    world(lambda minor, added: FUTURE)
    monkeypatch.setattr(revive, "_help_installed", lambda *a: revive.Try("starts"))
    assert main(["revive", "t"]) == 0
    out = capsys.readouterr().out
    assert "WORKS  t 1.0 starts with this:" in out and "uv tool install t\n" in out and "crashes when run with uvx" in out


def test_a_script_that_fails_installed_too_is_broken(world, monkeypatch, capsys):
    world(lambda minor, added: FUTURE)
    monkeypatch.setattr(revive, "_help_installed", lambda *a: revive.Try("broken", "SyntaxError"))
    assert main(["revive", "t"]) == 1 and "Not repaired: SyntaxError: from __future__" in capsys.readouterr().out


def test_the_trial_install_stays_out_of_the_users_tools(monkeypatch):
    seen = []

    def run(argv, timeout, extra=None):
        seen.append((argv, extra))
        if argv[0] == "uv":
            os.makedirs(extra["UV_TOOL_BIN_DIR"])
            tool = os.path.join(extra["UV_TOOL_BIN_DIR"], "t.exe" if os.name == "nt" else "t")
            open(tool, "w").close()
            os.chmod(tool, 0o755)
        return 0, ""
    monkeypatch.setattr(revive, "_run", run)
    assert revive._help_installed(["--python", "3.12"], "t", "t", 5).state == "starts"
    assert seen[0][0] == ["uv", "tool", "install", "--python", "3.12", "t"]
    assert len({os.path.dirname(e["UV_TOOL_DIR"]) for _, e in seen}) == 1 and not os.path.exists(seen[0][1]["UV_TOOL_DIR"])


@pytest.mark.parametrize("error, minor", [
    ("RuntimeError: There is no current event loop in thread 'MainThread'.", 13),
    ("AttributeError: module 'ast' has no attribute 'Str'", 13),
    ("AttributeError: module 'pkgutil' has no attribute 'find_loader'", 13),
    ("AttributeError: module 'pkgutil' has no attribute 'ImpImporter'. Did you mean: 'zipimporter'?", 11),
    ("AttributeError: module 'configparser' has no attribute 'SafeConfigParser'. Did you mean: 'RawConfigParser'?", 11),
    ("AttributeError: 'ConfigParser' object has no attribute 'readfp'. Did you mean: 'read'?", 11),
    ("AttributeError: module 'locale' has no attribute 'format'. Did you mean: '_format'?", 11),
    ("AttributeError: module 'ssl' has no attribute 'wrap_socket'", 11),
    ("AttributeError: module 'inspect' has no attribute 'getargspec'. Did you mean: 'getargs'?", 10),
    ("ImportError: cannot import name 'getargspec' from 'inspect' (/x/inspect.py)", 10),
    ("AttributeError: module 'asyncio' has no attribute 'coroutine'. Did you mean: 'coroutines'?", 10),
    ("AttributeError: module 'collections' has no attribute 'Mapping'", 9),
])
def test_a_name_python_dropped_goes_to_the_last_python_that_had_it(error, minor):
    found = revive.read_help(*crash(error))
    assert revive.next_step(found, 15, []) == (minor, None)
    assert revive.next_step(found, minor, []) is None  # that Python has it, so something else is wrong


@pytest.mark.parametrize("error", [
    "AttributeError: module 'mytool.ast' has no attribute 'Str'",
    "AttributeError: module 'asyncio' has no attribute 'coroutines_v2'",
    "RuntimeError: There is no current event loop in thread 'worker-1'.",
])
def test_an_error_that_only_looks_like_one_is_left_alone(error):
    assert revive.next_step(revive.read_help(*crash(error)), 15, []) is None


def test_a_tool_that_works_is_left_alone(world, capsys):
    calls = world(lambda minor, added: (0, "usage"))
    assert main(["revive", "t", "--yes"]) == 0 and len(calls) == 1
    assert "OK  t 1.0 starts as is." in capsys.readouterr().out


def test_an_old_release_is_never_passed_off_as_the_latest(world, capsys):
    world(lambda minor, added: (0, ""), version="0.1", latest="2.0", needs=">=3.16")
    assert main(["revive", "t"]) == 0
    assert "isn't the latest version, which is 2.0 and needs Python >=3.16." in capsys.readouterr().out
    world(lambda minor, added: (0, ""), version="0.1", latest="2.0", needs=">=2.6")
    assert main(["revive", "t"]) == 0
    assert "which is 2.0.\n" in capsys.readouterr().out


@pytest.mark.parametrize("code,text,state", [
    (0, "", "starts"),
    (2, "usage: aws <command>\naws: error: the following arguments are required: command", "starts"),
    (*crash("EOFError: EOF when reading a line"), "starts"),
    (*crash("SomeError: bad"), "broken"),
    (1, "Error: No module named 'telnetlib'", "broken"),
    (-11, "", "broken"),
    (139, "", "broken"),
    (3221225477, "", "broken"),
    (1, "  File \"x\", line 3\nSyntaxError: invalid syntax", "broken"),
    (1, "Something went wrong", "unsure"),
    (None, "", "unsure"),
])
def test_what_a_help_run_means(code, text, state):
    assert revive.read_help(code, text).state == state


OFFLINE = "No solution found\nPackages were unavailable because the network was disabled."


@pytest.mark.parametrize("text,state,why", [
    ("error: Could not connect, are you offline?", "unsure", "package index"),
    (OFFLINE, "unsure", "package index"),
    ("No solution found: Because the-tool was not found in the package registry", "nothing", "no package with that name"),
    ("No solution found: Because helper was not found in the package registry and the-tool", "failed", "it needs `helper`"),
    ("something new", "unsure", "something new"),
])
def test_what_a_failed_install_means(text, state, why):
    found = revive.read_install(1, text, "the_tool")
    assert found.state == state and why in found.why


def test_a_tool_that_needs_a_newer_python_gets_one(world, capsys):
    old = (1, "error: No solution found: current Python does not satisfy Python>=3.12")
    calls = world(lambda minor, added: (0, "") if minor >= 12 else old, default=10)
    assert main(["revive", "t"]) == 0 and len(calls) == 2
    assert "--python 3.12 t" in capsys.readouterr().out


def test_an_older_default_python_is_not_swapped_for_a_newer_one(world):
    calls = world(lambda minor, added: BUILD, default=12)
    assert main(["revive", "t"]) == 1
    assert [a for c in calls for a in c if a.startswith("3.")] == ["3.11", "3.10", "3.9"]


def test_the_packages_own_command_is_tested(world, monkeypatch, capsys):
    world(lambda minor, added: (0, ""), commands=["sgpt"])
    real, seen = revive._run, []
    monkeypatch.setattr(revive, "_run", lambda argv, t, extra=None: seen.append(argv) or real(argv, t, extra))
    assert main(["revive", "shell-gpt"]) == 0 and seen[-1][-2:] == ["sgpt", "--help"]
    assert "(its command is `sgpt`)" in capsys.readouterr().out


def test_a_package_without_a_command_is_not_called_working(world, capsys):
    world(lambda minor, added: (0, ""), commands=[])
    assert main(["revive", "t"]) == 1 and "no command of its own" in capsys.readouterr().out


@pytest.mark.parametrize("tool", ["--index-url=http://x", "git+https://x/y", "../here", "a b", "x==1", "a;b", ""])
def test_only_a_plain_pypi_name_is_accepted(world, tool):
    calls = world(lambda minor, added: (0, ""))
    with pytest.raises(SystemExit):
        main(["revive", tool])
    assert not calls


@pytest.mark.parametrize("answer,installs", [("y", 1), ("n", 0), ("", 0), (EOFError, 0), (KeyboardInterrupt, 0)])
def test_nothing_is_installed_without_a_yes(world, monkeypatch, answer, installs):
    world(lambda minor, added: (0, "") if minor == 11 else missing("imp"))
    ran = []
    monkeypatch.setattr(sys, "stdin", type("S", (), {"isatty": lambda self: True})())

    def ask(prompt):
        if isinstance(answer, str):
            return answer
        raise answer
    monkeypatch.setattr("builtins.input", ask)
    monkeypatch.setattr(revive.subprocess, "run", lambda argv, **k: ran.append(argv) or type("R", (), {"returncode": 0})())
    assert main(["revive", "t"]) == (130 if answer is KeyboardInterrupt else 0) and len(ran) == installs
    assert all(argv == ["uv", "tool", "install", "--python", "3.11", "t"] for argv in ran)


def test_stopping_the_install_is_clean(world, monkeypatch, capsys):
    world(lambda minor, added: (0, "") if minor == 11 else missing("imp"))

    def stopped(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(revive.subprocess, "run", stopped)
    assert main(["revive", "t", "--yes"]) == 130 and "Stopped." in capsys.readouterr().err


def python(code, timeout=20):
    return revive._run([sys.executable, "-c", code], timeout)


def test_a_run_that_hangs_is_stopped():
    started = time.monotonic()
    assert python("import time; time.sleep(60)", 1) == (None, "")
    assert time.monotonic() - started < 20


def test_what_a_tool_leaves_running_does_not_hold_it_up():
    started = time.monotonic()
    code, text = python("import subprocess, sys; "
                        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)']); print(p.pid)")
    assert code == 0 and time.monotonic() - started < 15  # it didn't wait for the child
    if os.name != "nt":
        pid, deadline = int(text), time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        pytest.fail("the process it left behind is still running")


def test_a_tool_cannot_drive_the_terminal():
    code, text = python(r"print('a\x1b]0;PWNED\x07b\x1b[2Jc\x1b[31md\x9b2Je\rf')")
    assert code == 0 and "\x1b" not in text and "\x07" not in text and "\x9b" not in text and "\r" not in text.strip()
    assert "PWNED" not in text


def test_a_tool_that_prints_a_check_mark_is_not_broken(monkeypatch):
    monkeypatch.setenv("PYTHONIOENCODING", "ascii")
    assert python(r"print('\u2713 ok')") == (0, "\u2713 ok\n")


def test_color_is_off_for_what_it_reads(monkeypatch):
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert python("import os; print(os.environ.get('FORCE_COLOR'), os.environ['NO_COLOR'])")[1].split() == ["None", "1"]


def test_uv_installed_only_beside_us_is_found(monkeypatch):
    monkeypatch.setattr(revive.shutil, "which", lambda name, path=None: None if path is not None else "/venv/bin/" + name)
    assert revive._program("uvx") == "/venv/bin/uvx"


def test_the_command_can_be_pasted_on_windows():
    argv = ["uv", "tool", "install", "--with", "setuptools<81", "--with", "psycopg[binary]", "x"]
    assert revive._quote(argv, True) == 'uv tool install --with "setuptools<81" --with "psycopg[binary]" x'


@pytest.mark.parametrize("value", ["inf", "nan", "0", "-1", "x"])
def test_a_timeout_has_to_be_a_real_number(value):
    with pytest.raises(SystemExit):
        main(["revive", "t", "--timeout", value])
