import re

import pytest

from mcp_doctor import checkup, revive
from mcp_doctor.cli import main


def crash(line):
    return 1, f'Traceback (most recent call last):\n  File "x.py", line 1, in <module>\n{line}\n'


def missing(module):
    return crash(f"ModuleNotFoundError: No module named '{module}'")


BUILD = (1, "error: Failed to build `tiktoken==0.7.0`\n  cause: ModuleNotFoundError: No module named 'click'\n")


@pytest.fixture
def world(monkeypatch):
    """A fake uvx: `answer(python minor or None, added packages)` decides each --help run."""
    calls = []

    def setup(answer, version="1.0", latest="1.0", needs=""):
        def run(argv, timeout):
            minor = re.search(r"--python 3\.(\d+)", " ".join(argv))
            minor = int(minor[1]) if minor else None
            if "-c" in argv:
                return 0, f"version={version(minor) if callable(version) else version}\n"
            calls.append(argv)
            return answer(minor, [argv[i + 1] for i, a in enumerate(argv) if a == "--with"])
        monkeypatch.setattr(revive, "_run", run)
        monkeypatch.setattr(revive.shutil, "which", lambda *a, **k: "/bin/uvx")
        monkeypatch.setattr(checkup, "_pypi_latest", lambda name: {"info": {"version": latest, "requires_python": needs}})
        monkeypatch.setattr(checkup, "_uvx_package", lambda server, env: ("t", []))
        return calls
    return setup


def test_a_removed_module_goes_straight_to_the_last_python_that_had_it(world, capsys):
    calls = world(lambda minor, added: (0, "") if minor == 11 else missing("distutils.spawn"))
    assert main(["revive", "thefuck"]) == 0
    assert "uv tool install --python 3.11 thefuck" in capsys.readouterr().out and len(calls) == 2


def test_one_repair_can_uncover_the_next(world, capsys):
    def answer(minor, added):
        if minor is None or minor > 12:
            return BUILD
        return (0, "") if added == ["setuptools<81"] else missing("pkg_resources")
    world(answer)
    assert main(["revive", "t"]) == 0
    out = capsys.readouterr().out
    assert "--python 3.12 --with " in out and "setuptools<81" in out


def test_an_unknown_module_is_never_installed_by_its_name(world, capsys):
    calls = world(lambda minor, added: missing("totally_unknown"))
    assert main(["revive", "t"]) == 1 and len(calls) == 1
    assert "Not repaired" in capsys.readouterr().out


def test_a_module_missing_while_building_is_not_added(world):
    calls = world(lambda minor, added: BUILD)
    assert main(["revive", "t"]) == 1
    assert len(calls) == 1 + len(revive.PYTHONS) and not any("--with" in c for c in calls)


def test_it_does_not_go_round_in_circles(world):
    calls = world(lambda minor, added: missing("click"))
    assert main(["revive", "t"]) == 1 and len(calls) == 2


def test_a_tool_that_works_is_left_alone(world, capsys):
    calls = world(lambda minor, added: (0, "usage"))
    assert main(["revive", "t", "--yes"]) == 0 and len(calls) == 1
    assert "Nothing to repair" in capsys.readouterr().out


def test_an_old_release_picked_for_a_new_python_is_not_called_working(world, capsys):
    world(lambda minor, added: (0, ""), version=lambda minor: "2.0" if minor == 12 else "0.1", latest="2.0", needs="<3.13,>=3.10")
    assert main(["revive", "t"]) == 0
    assert "--python 3.12" in capsys.readouterr().out


def test_an_old_release_that_cannot_be_avoided_is_named(world, capsys):
    world(lambda minor, added: (0, ""), version="0.1", latest="2.0")
    assert main(["revive", "t"]) == 0 and "the latest version is 2.0" in capsys.readouterr().out


@pytest.mark.parametrize("code,text,state", [
    (0, "", "starts"),
    (2, "usage: aws <command>\naws: error: the following arguments are required: command", "starts"),
    (*crash("EOFError: EOF when reading a line"), "starts"),
    (*crash("SomeError: bad"), "broken"),
    (None, "", "unsure"),
    (2, "error: Could not connect, are you offline?", "unsure"),
    (1, "Because x was not found in the package registry", "stop"),
    (1, "Package `rich` does not provide any executables.", "stop"),
])
def test_what_a_run_means(code, text, state):
    assert revive.read(code, text).state == state


def test_a_command_with_another_name_is_found(world, capsys):
    listing = "An executable named `gpt` is not provided by package `gpt`.\nThe following executables are available:\n- sgpt\n"
    calls = world(lambda minor, added: (0, ""))
    real = revive._run
    revive._run = lambda argv, t: (1, listing) if argv[-2:] == ["gpt", "--help"] else real(argv, t)
    assert main(["revive", "gpt"]) == 0 and calls[-1][-2:] == ["sgpt", "--help"]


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
    monkeypatch.setattr(revive.sys, "stdin", type("S", (), {"isatty": lambda self: True})())

    def ask(prompt):
        if isinstance(answer, str):
            return answer
        raise answer
    monkeypatch.setattr("builtins.input", ask)
    monkeypatch.setattr(revive.subprocess, "run", lambda argv, **k: ran.append(argv) or type("R", (), {"returncode": 0})())
    assert main(["revive", "t"]) == 0 and len(ran) == installs
    assert all(argv == ["uv", "tool", "install", "--python", "3.11", "t"] for argv in ran)


def test_a_run_that_hangs_is_stopped():
    import sys
    import time
    started = time.monotonic()
    assert revive._run([sys.executable, "-c", "import time; time.sleep(60)"], 1) == (None, "")
    assert time.monotonic() - started < 20
