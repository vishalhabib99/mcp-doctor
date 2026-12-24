"""`checkup --fix` edits people's config files, so what it may change is pinned here."""

import json
import os
import sys
import textwrap
from pathlib import Path

import pytest

from mcp_doctor import checkup, history, repair
from mcp_doctor.cli import main

FIXTURE = str(Path(__file__).parent / "fixtures" / "checkup_server.py")
NEW = ["--with", "mcp<2"]


@pytest.fixture
def home(tmp_path, monkeypatch):
    folder, work, tools = tmp_path / "home", tmp_path / "work", tmp_path / "bin"
    for f in (folder, work, tools):
        f.mkdir()
    monkeypatch.setattr(Path, "home", lambda: folder)
    for name in ("APPDATA", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(folder / name))
    for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(work)
    monkeypatch.setattr(checkup, "held_back", lambda server: None)
    # A stand-in for uvx: "old" needs an older mcp, "both" needs a newer Python too, "never" can't be repaired.
    uvx = tools / "uvx"
    uvx.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import os, sys
        args = sys.argv[1:]
        name = next(a for a in args if a in ("old", "both", "never", "fine", "nokey"))
        if name == "both" and "3.13" not in args:
            sys.exit("No solution found when resolving: the current Python version (3.12) does not satisfy Python>=3.13")
        if name == "never" or name != "fine" and "mcp<2" not in args:
            sys.exit("ModuleNotFoundError: No module named 'mcp.server.fastmcp'")
        if name == "nokey":
            sys.exit("Error: BRAVE_API_KEY environment variable is required")
        os.execv({sys.executable!r}, [{sys.executable!r}, {FIXTURE!r}, "ok"])
        """))
    uvx.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])
    return folder


posix = pytest.mark.skipif(os.name == "nt", reason="the stand-in uvx is a script")


def cursor(home, text):
    path = home / ".cursor" / "mcp.json"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(text.encode())
    return path


def config(**servers):
    return json.dumps({"mcpServers": {n: {"command": "uvx", "args": a} for n, a in servers.items()}}, indent=2)


# --- editing the file ----------------------------------------------------------------


@pytest.mark.parametrize("text, expected", [
    ('{"mcpServers": {"s": {"args": ["old"]}}}', '{"mcpServers": {"s": {"args": ["--with", "mcp<2", "old"]}}}'),
    ('{"mcpServers":{"s":{"args":[ "old" ]}}}', '{"mcpServers":{"s":{"args":[ "--with", "mcp<2", "old" ]}}}'),
    ('{\r\n  "mcpServers": {"s": {"args": [\r\n      "old"\r\n    ]}}}',
     '{\r\n  "mcpServers": {"s": {"args": [\r\n      "--with",\r\n      "mcp<2",\r\n      "old"\r\n    ]}}}'),
    ('// mine\n{"mcpServers": {/* [ */ "s": {"env": {"A": "]\\"["}, "args": ["old",], },},}',
     '// mine\n{"mcpServers": {/* [ */ "s": {"env": {"A": "]\\"["}, "args": ["--with", "mcp<2", "old",], },},}'),
    ('\ufeff{"mcpServers": {"s": {"args": ["é"]}}, "n": [1e3, null, -2]}',
     '\ufeff{"mcpServers": {"s": {"args": ["--with", "mcp<2", "é"]}}, "n": [1e3, null, -2]}'),
])
def test_only_the_new_options_are_added_to_the_text(tmp_path, text, expected):
    path = tmp_path / "mcp.json"
    path.write_bytes(text.encode())
    assert repair.add_options(path, ("mcpServers", "s"), NEW).decode() == expected


@pytest.mark.skipif(sys.version_info < (3, 11), reason="reading TOML needs Python 3.11")
def test_a_codex_config_keeps_its_comments(tmp_path):
    path = tmp_path / "config.toml"
    text = '# mine\n[mcp_servers.other]\nargs = ["x"]\n\n[mcp_servers."s"] # this\ncommand = "uvx"\nargs = ["old"] # keep\n[mcp_servers.s.env]\nargs = "no"\n'
    path.write_text(text)
    got = repair.add_options(path, ("mcp_servers", "s"), NEW).decode()
    assert got == text.replace('args = ["old"]', 'args = ["--with", "mcp<2", "old"]')


@pytest.mark.parametrize("text", [
    '{"mcpServers": {"s": {"command": "uvx"}}}',
    '{"mcpServers": {"s": {"args": []}}}',
    '{"mcpServers": {"s": {"args": ["old"]}},',
])
def test_a_file_it_cannot_edit_exactly_is_refused(tmp_path, text):
    path = tmp_path / "mcp.json"
    path.write_text(text)
    assert repair.add_options(path, ("mcpServers", "s"), NEW) is None


def test_a_file_that_changed_meanwhile_is_left_alone(home, tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text("newer")
    with pytest.raises(OSError, match="changed"):
        repair.write(path, b"older", b"mine")
    assert path.read_text() == "newer"
    assert os.listdir(tmp_path / "home" / "XDG_STATE_HOME" / "mcp-doctor" / "backups") == [] if os.name != "nt" else True
    assert not list(tmp_path.glob(".mcp-doctor-*"))


@posix
def test_a_linked_config_stays_a_link_and_keeps_its_mode(home, tmp_path):
    real, link = tmp_path / "dotfile.json", tmp_path / "mcp.json"
    real.write_text("old")
    real.chmod(0o640)
    link.symlink_to(real)
    kept = repair.write(link, b"old", b"new")
    assert link.is_symlink() and real.read_text() == "new" and real.stat().st_mode & 0o777 == 0o640
    assert kept.read_text() == "old" and kept.stat().st_mode & 0o077 == 0


# --- the whole command ---------------------------------------------------------------


@posix
def test_a_repair_that_works_is_made_and_the_old_file_is_kept(home, capsys):
    before = config(s=["old"], good=["fine"])
    path = cursor(home, before)
    assert main(["checkup", "--fix", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "s: works with --with mcp<2 (2 tools)" in out and "Repaired 1 server" in out
    servers = json.loads(path.read_text())["mcpServers"]
    assert servers["s"]["args"] == [*NEW, "old"] and servers["good"]["args"] == ["fine"]
    [kept] = (history.file().parent / "backups").iterdir()
    assert kept.read_text() == before
    assert main(["checkup", "--fix", "--yes"]) == 0
    assert "Nothing to repair" in capsys.readouterr().out


@posix
def test_one_repair_can_uncover_the_next(home, capsys):
    path = cursor(home, config(s=["both"]))
    assert main(["checkup", "--fix", "--yes"]) == 0
    assert json.loads(path.read_text())["mcpServers"]["s"]["args"] == ["--with", "mcp<2", "--python", "3.13", "both"]


@posix
def test_a_repair_that_does_not_work_changes_nothing(home, capsys):
    path = cursor(home, config(s=["never"]))
    before = path.read_bytes()
    assert main(["checkup", "--fix", "--yes"]) == 1
    assert "didn't get it working" in capsys.readouterr().out
    assert path.read_bytes() == before and not (history.file().parent / "backups").exists()


@posix
def test_a_second_problem_a_repair_cannot_solve_is_named(home, capsys):
    path = cursor(home, config(s=["nokey"]))
    before = path.read_bytes()
    assert main(["checkup", "--fix", "--yes"]) == 1
    assert "still wrong: it needs a setting it didn't get" in capsys.readouterr().out and path.read_bytes() == before


@posix
@pytest.mark.parametrize("answer", ["n", "", "yep", EOFError])
def test_anything_but_yes_changes_nothing(home, capsys, monkeypatch, answer):
    path = cursor(home, config(s=["old"]))
    before = path.read_bytes()

    def reply(prompt):
        if answer is EOFError:
            raise EOFError
        return answer
    results = [checkup.check(s, 20) for s in checkup.read_servers("Cursor", path)]
    repair.run(results, [("Cursor", path, None)], 20, False, ask=reply)
    assert "Nothing was changed" in capsys.readouterr().out and path.read_bytes() == before


@posix
def test_the_same_server_in_two_apps_is_repaired_in_both(home):
    cursor(home, config(s=["old"]))
    other = home / ".codeium" / "windsurf" / "mcp_config.json"
    other.parent.mkdir(parents=True)
    other.write_text(config(s=["old"]))
    assert main(["checkup", "--fix", "--yes"]) == 0
    for path in (home / ".cursor" / "mcp.json", other):
        assert json.loads(path.read_text())["mcpServers"]["s"]["args"] == [*NEW, "old"]


@posix
def test_a_claude_code_folder_entry_is_repaired_in_place(home):
    entry = {"command": "uvx", "args": ["old"]}
    path = home / ".claude.json"
    path.write_text(json.dumps({"n": 1, "projects": {str(home): {"mcpServers": {"s": entry}, "x": [1]}}}))
    assert main(["checkup", "--fix", "--yes"]) == 0
    assert json.loads(path.read_text()) == {
        "n": 1, "projects": {str(home): {"mcpServers": {"s": {**entry, "args": [*NEW, "old"]}}, "x": [1]}}}


@posix
def test_a_cloned_folders_config_is_only_touched_with_project(home):
    path = Path.cwd() / ".mcp.json"
    path.write_text(config(s=["old"]))
    before = path.read_bytes()
    main(["checkup", "--fix", "--yes"])
    assert path.read_bytes() == before
    assert main(["checkup", "--fix", "--yes", "--project"]) == 0
    assert json.loads(path.read_text())["mcpServers"]["s"]["args"] == [*NEW, "old"]


@posix
def test_secrets_stay_out_of_the_output(home, capsys):
    cursor(home, json.dumps({"mcpServers": {"s": {"command": "uvx", "args": ["old", "--api-key", "hunter2-secret"],
                                                  "env": {"T": "hunter3-secret"}}}}))
    assert main(["checkup", "--fix", "--yes"]) == 0
    out = capsys.readouterr()
    assert "hunter" not in out.out + out.err


@posix
def test_a_python_the_user_chose_is_not_overruled(home):
    path = cursor(home, config(s=["--python", "3.12", "both"]))
    before = path.read_bytes()
    assert main(["checkup", "--fix", "--yes"]) == 1 and path.read_bytes() == before


@pytest.mark.parametrize("flags", [["--fix", "--json"], ["--fix", "--list"], ["--yes"]])
def test_flags_that_do_not_go_together(home, flags):
    with pytest.raises(SystemExit):
        main(["checkup", *flags])
