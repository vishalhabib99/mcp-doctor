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
        name = next(a for a in args if a in ("old", "both", "never", "fine", "nokey", "pinned", "three"))
        if name == "both" and "3.13" not in args:
            sys.exit("No solution found when resolving: the current Python version (3.12) does not satisfy Python>=3.13")
        if name == "three" and "3.13" not in args:
            sys.exit("No solution found when resolving: the current Python version (3.12) does not satisfy Python>=3.13")
        if name in ("pinned", "three") and "pydantic<2.14" not in args:
            sys.exit("ImportError: cannot import name 'eval_type_backport' from 'pydantic._internal._typing_extra' (/x.py)")
        if name == "pinned":
            name = "fine"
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
def test_only_the_new_options_are_added_to_the_text(text, expected):
    assert repair.add_options(text.encode(), ".json", ("mcpServers", "s"), NEW).decode() == expected


@pytest.mark.skipif(sys.version_info < (3, 11), reason="reading TOML needs Python 3.11")
def test_a_codex_config_keeps_its_comments():
    text = '# mine\n[mcp_servers.other]\nargs = ["x"]\n\n[mcp_servers."s"] # this\ncommand = "uvx"\nargs = ["old"] # keep\n[mcp_servers.s.env]\nargs = "no"\n'
    got = repair.add_options(text.encode(), ".toml", ("mcp_servers", "s"), NEW).decode()
    assert got == text.replace('args = ["old"]', 'args = ["--with", "mcp<2", "old"]')


@pytest.mark.parametrize("text", [
    '{"mcpServers": {"s": {"command": "uvx"}}}',
    '{"mcpServers": {"s": {"args": []}}}',
    '{"mcpServers": {"s": {"args": ["old"]}},',
])
def test_a_file_it_cannot_edit_exactly_is_refused(text):
    assert repair.add_options(text.encode(), ".json", ("mcpServers", "s"), NEW) is None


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
def test_a_zed_server_in_context_servers_is_repaired_in_place(home):
    path = dict(checkup.user_configs(home))["Zed"]
    path.parent.mkdir(parents=True)
    entry = {"command": "uvx", "args": ["old"]}
    path.write_text("// Zed's own settings\n" + json.dumps({"context_servers": {"s": entry}}, indent=2))
    assert main(["checkup", "--fix", "--yes"]) == 0
    text = path.read_text()
    assert text.startswith("// Zed's own settings\n")
    assert json.loads(text[text.index("{"):]) == {"context_servers": {"s": {**entry, "args": [*NEW, "old"]}}}


@posix
def test_a_server_added_with_clines_cli_is_repaired_in_place(home, monkeypatch):
    path = home / "cline.json"
    monkeypatch.setenv("CLINE_MCP_SETTINGS_PATH", str(path))
    entry = {"transport": {"type": "stdio", "command": "uvx", "args": ["old"]}, "disabled": False}
    path.write_text(json.dumps({"mcpServers": {"s": entry}}))
    assert main(["checkup", "--fix", "--yes"]) == 0
    entry["transport"]["args"] = [*NEW, "old"]
    assert json.loads(path.read_text()) == {"mcpServers": {"s": entry}}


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


# --- found in review: each of these damaged a config or gave a wrong answer ----------


def args(path, name="s"):
    return json.loads(path.read_text())["mcpServers"][name]["args"]


@posix
def test_two_apps_sharing_one_file_get_the_options_once(home, capsys):
    path = cursor(home, config(s=["both"]))
    other = home / ".codeium" / "windsurf" / "mcp_config.json"
    other.parent.mkdir(parents=True)
    other.symlink_to(path)
    assert main(["checkup", "--fix", "--yes"]) == 0
    assert "s in Cursor and Windsurf" in capsys.readouterr().out
    assert args(path) == ["--with", "mcp<2", "--python", "3.13", "both"]
    path.write_text(config(s=["old"]))
    assert main(["checkup", "--fix", "--yes", "--config", str(path), "--config", str(path)]) == 0
    assert args(path) == [*NEW, "old"]


@posix
@pytest.mark.parametrize("meanwhile", [
    config(s=[*NEW, "old"]), config(s=["other"]), config(), "{'mcpServers': {}}", "[" * 100_000, ""])
def test_an_entry_changed_during_the_question_is_left_alone(home, capsys, meanwhile):
    path = cursor(home, config(s=["old"]))
    results = [checkup.check(s, 20) for s in checkup.read_servers("Cursor", path)]

    def reply(prompt):
        path.write_text(meanwhile)
        return "y"
    after = repair.run(results, [("Cursor", path, None)], 20, False, ask=reply)
    assert path.read_text() == meanwhile and [r.status for r in after] == [checkup.BROKEN]
    assert "unchanged" in capsys.readouterr().out


@posix
def test_other_changes_to_the_file_during_the_question_are_kept(home):
    path = cursor(home, config(s=["old"]))
    results = [checkup.check(s, 20) for s in checkup.read_servers("Cursor", path)]

    def reply(prompt):
        path.write_text(config(new=["fine"], s=["old"]))
        return "y"
    repair.run(results, [("Cursor", path, None)], 20, False, ask=reply)
    assert args(path) == [*NEW, "old"] and args(path, "new") == ["fine"]


@posix
def test_a_copy_in_a_plugin_stays_broken_and_is_named(home, capsys):
    path = cursor(home, config(s=["old"]))
    plugin = home / "plug"
    (home / ".claude" / "plugins").mkdir(parents=True)
    plugin.mkdir()
    (plugin / ".mcp.json").write_text(config(s=["old"]))
    (home / ".claude" / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"plugins": {"plug@m": [{"installPath": str(plugin)}]}}))
    (home / ".claude" / "settings.json").write_text(json.dumps({"enabledPlugins": {"plug@m": True}}))
    assert main(["checkup", "--fix", "--yes"]) == 1
    out = capsys.readouterr().out
    assert "also comes from plug plugin" in out and "repaired in Cursor only" in out and "Repaired" not in out
    assert args(path) == [*NEW, "old"] and args(plugin / ".mcp.json") == ["old"]


@posix
def test_a_repair_that_works_is_kept_when_the_next_one_fails(home, monkeypatch):
    path = cursor(home, config(s=["old"]))
    monkeypatch.setattr(checkup, "held_back", lambda s: ("old release", "fix", ["--python", "9.9"])
                        if "--python" not in s.args else None)
    real = checkup._check
    monkeypatch.setattr(checkup, "_check", lambda s, t: checkup.Result(s, checkup.BROKEN, [("no", "")])
                        if "9.9" in s.args else real(s, t))
    assert main(["checkup", "--fix", "--yes"]) == 0
    assert args(path) == [*NEW, "old"]


@posix
def test_the_servers_own_p_option_is_not_a_python_choice(home):
    path = cursor(home, config(s=["both", "-p", "8080"]))
    assert main(["checkup", "--fix", "--yes"]) == 0
    assert args(path) == ["--with", "mcp<2", "--python", "3.13", "both", "-p", "8080"]


@pytest.mark.parametrize("given, expected", [
    (["-p", "3.12", "x"], True), (["-p3.12", "x"], True), (["--python=3.12", "x"], True),
    (["--with", "-p", "x"], False), (["x", "--python", "3"], False), (["-q", "--from", "a", "b", "-p"], False)])
def test_which_python_option_counts(given, expected):
    assert checkup._picks_python(given) is expected


@posix
def test_stopping_at_the_question_changes_nothing(home, capsys, monkeypatch):
    path = cursor(home, config(s=["old"]))
    before = path.read_bytes()

    def stop(*a):
        raise KeyboardInterrupt
    monkeypatch.setattr("builtins.input", stop)
    monkeypatch.setattr(repair.run, "__defaults__", (stop, print))
    assert main(["checkup", "--fix"]) == 130
    assert "Stopped." in capsys.readouterr().err and path.read_bytes() == before


@posix
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can write anywhere")
@pytest.mark.parametrize("locked", ["file", "folder"])
def test_one_locked_config_is_reported_and_leaves_no_copies(home, capsys, locked):
    path = cursor(home, config(s=["old"]))
    other = home / ".codeium" / "windsurf" / "mcp_config.json"
    other.parent.mkdir(parents=True)
    other.write_text(config(s=["old"]))
    lock, mode = (other, 0o400) if locked == "file" else (other.parent, 0o500)
    lock.chmod(mode)
    try:
        assert main(["checkup", "--fix", "--yes"]) == 1
    finally:
        lock.chmod(0o700)
    out = capsys.readouterr().out
    assert "s in Windsurf is unchanged" in out and "s: repaired in Cursor only" in out and "Repaired" not in out
    assert args(path) == [*NEW, "old"] and args(other) == ["old"]
    assert len(list((history.file().parent / "backups").iterdir())) == 1


@pytest.mark.parametrize("stage", ["before", "after"])
def test_an_interrupted_write_never_loses_the_old_file(home, tmp_path, monkeypatch, stage):
    path = tmp_path / "mcp.json"
    path.write_bytes(b"old")
    real = os.replace

    def replace(a, b):
        if stage == "after":
            real(a, b)
        raise KeyboardInterrupt
    monkeypatch.setattr(repair.os, "replace", replace)
    with pytest.raises(KeyboardInterrupt):
        repair.write(path, b"old", b"new")
    kept = [f.read_bytes() for f in (history.file().parent / "backups").iterdir()]
    assert (path.read_bytes(), kept) == ((b"old", []) if stage == "before" else (b"new", [b"old"]))
    assert not list(tmp_path.glob(".mcp-doctor-*"))


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can write anywhere")
def test_a_read_only_file_stays_as_it_is(home, tmp_path):
    path = tmp_path / "mcp.json"
    path.write_bytes(b"old")
    path.chmod(0o400)
    try:
        with pytest.raises(OSError, match="read-only"):
            repair.write(path, b"old", b"new")
    finally:
        path.chmod(0o600)
    assert path.read_bytes() == b"old" and not (history.file().parent / "backups").exists()


@posix
def test_the_question_names_the_claude_code_folder(home, capsys):
    entry = {"mcpServers": {"s": {"command": "uvx", "args": ["old"]}}}
    a, b = home / "a", home / "b"
    a.mkdir()
    b.mkdir()
    (home / ".claude.json").write_text(json.dumps({"projects": {str(a): entry, str(b): entry}}))
    assert main(["checkup", "--fix", "--yes"]) == 0
    out = capsys.readouterr().out
    assert f"s in Claude Code for {a}:" in out and f"s in Claude Code for {b}:" in out


@posix
@pytest.mark.parametrize("server, expected", [
    ("pinned", ["--with", "pydantic<2.14"]),
    ("three", ["--with", "mcp<2", "--with", "pydantic<2.14", "--python", "3.13"])])
def test_an_old_mcp_that_breaks_with_new_pydantic_is_repaired(home, server, expected):
    path = cursor(home, config(s=[server]))
    assert main(["checkup", "--fix", "--yes"]) == 0
    assert args(path) == [*expected, server]


def test_the_pydantic_fix_outside_uvx_is_advice_only():
    text = "ImportError: cannot import name 'eval_type_backport' from 'pydantic._internal._typing_extra'"
    failure = checkup.explain_stderr(text, checkup.Server("s", ["Cursor"], command="python"), "it exits")
    assert "install `pydantic<2.14`" in failure.fix and failure.repair is None
