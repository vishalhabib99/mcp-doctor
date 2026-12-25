"""`checkup --fix` for servers whose saved npx copy is damaged. It renames a folder in the user's npm cache."""

import io
import json
import sys
import textwrap

import pytest
from test_repair import FIXTURE, cursor, home, posix  # noqa: F401

from mcp_doctor import checkup, npx_copy
from mcp_doctor.cli import main

COPY = "0cf317c41bb7e3f3"
MISSING = "Error [ERR_MODULE_NOT_FOUND]: Cannot find package 'ajv' imported from {}/node_modules/sdk/x.js"
OTHER_NODE = ("Error: The module '{}/node_modules/better-sqlite3/x.node'\nwas compiled against a different Node.js version using\n"
              "NODE_MODULE_VERSION 127. This version of Node.js requires\nNODE_MODULE_VERSION 137.")


@pytest.fixture
def cache(home, monkeypatch):  # noqa: F811
    """Stand-ins for npm and npx. npx makes a copy when there is none, and `bad` crashes from any copy."""
    folder = home / "npm"
    monkeypatch.setenv("npm_config_cache", str(folder))
    tools = home.parent / "bin"
    (tools / "npm").write_text(f"#!{sys.executable}\nimport os\nprint(os.environ['npm_config_cache'])\n")
    (tools / "npx").write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import json, os, sys
        copy = os.path.join(os.environ["npm_config_cache"], "_npx", {COPY!r})
        if not os.path.isdir(copy):
            os.makedirs(copy)
            open(os.path.join(copy, "package.json"), "w").write(json.dumps({{"_npx": {{"packages": ["x"]}}}}))
        error = os.path.join(copy, "error")
        if "bad" in sys.argv:
            sys.exit({MISSING!r}.format(copy))
        if os.path.exists(error):
            sys.exit(open(error).read().format(copy))
        os.execv({sys.executable!r}, [{sys.executable!r}, {FIXTURE!r}, "ok"])
        """))
    for name in ("npm", "npx"):
        (tools / name).chmod(0o755)
    return folder / "_npx"


def damage(cache, error=MISSING):
    (cache / COPY).mkdir(parents=True)
    (cache / COPY / "package.json").write_text('{"_npx": {"packages": ["x"]}}')
    (cache / COPY / "error").write_text(error)


def setup(home, *names, package="x"):  # noqa: F811
    return cursor(home, json.dumps({"mcpServers": {n: {"command": "npx", "args": ["-y", package], "env": {"N": n}} for n in names}}))


@posix
@pytest.mark.parametrize("error, said", [(MISSING, "can't find `ajv`"), (OTHER_NODE, "built for another version of Node")])
def test_a_damaged_copy_is_set_aside_and_kept(home, cache, capsys, error, said):  # noqa: F811
    damage(cache, error)
    path = setup(home, "s")
    before = path.read_bytes()
    assert main(["checkup", "--fix", "--yes"]) == 0
    out = capsys.readouterr().out
    assert said in out and "s: works from a fresh copy (2 tools)" in out and "Repaired 1 server" in out
    [kept] = cache.iterdir()
    assert kept.name.startswith(COPY + ".old-") and (kept / "error").exists() and path.read_bytes() == before
    assert main(["checkup"]) == 0


@posix
def test_nothing_is_renamed_without_a_yes(home, cache, capsys, monkeypatch):  # noqa: F811
    damage(cache)
    setup(home, "s")
    monkeypatch.setattr("sys.stdin", io.StringIO("n\n"))
    assert main(["checkup", "--fix"]) == 1
    assert "Nothing was changed" in capsys.readouterr().out and [f.name for f in cache.iterdir()] == [COPY]


@posix
def test_a_package_that_is_broken_for_everyone_is_not_called_damaged(home, cache, capsys):  # noqa: F811
    damage(cache)
    setup(home, "s", package="bad")
    assert main(["checkup", "--fix", "--yes"]) == 1
    assert "the package itself is broken" in capsys.readouterr().out and [f.name for f in cache.iterdir()] == [COPY]


@posix
def test_two_servers_that_share_a_copy_are_repaired_together(home, cache, capsys):  # noqa: F811
    damage(cache)
    setup(home, "a", "b")
    assert main(["checkup", "--fix", "--yes"]) == 0
    assert "Repaired 2 servers" in capsys.readouterr().out and len(list(cache.iterdir())) == 1


@posix
def test_only_a_folder_npx_made_is_touched(home, cache, tmp_path):  # noqa: F811
    server = checkup.Server("s", [], command="npx")
    assert npx_copy.folder(COPY, server) is None  # not there
    (cache / COPY).mkdir(parents=True)
    (cache / COPY / "package.json").write_text('{"name": "mine"}')
    assert npx_copy.folder(COPY, server) is None  # not made by npx
    (cache / COPY / "package.json").write_text('{"_npx": {}}')
    assert npx_copy.folder(COPY, server) == cache / COPY
    (cache / COPY).rename(tmp_path / "elsewhere")
    (cache / COPY).symlink_to(tmp_path / "elsewhere")
    assert npx_copy.folder(COPY, server) is None


@pytest.mark.parametrize("text, copy", [
    (f"/home/a b/.npm/_npx/{COPY}/node_modules/x", COPY),
    (rf"C:\Users\me\AppData\Local\npm-cache\_npx\{COPY}\node_modules\x", COPY),
    ("/x/_npx/../../etc/node_modules", None),
    ("/srv/app/node_modules/x", None),
])
def test_only_an_id_is_taken_from_the_message(text, copy):
    assert npx_copy.named_in(text) == copy


def test_a_server_outside_npx_is_not_offered_a_fresh_copy():
    for text in ("Error: Cannot find module '/srv/app/x.js'", OTHER_NODE.format("/srv/app")):
        f = checkup.explain_stderr(text, checkup.Server("s", [], command="node"), "it exits")
        assert f.npx_copy is None and "fresh copy" not in f.fix
    assert "another version of Node" in f.problem


def test_the_missing_part_is_named_without_its_path():
    text = rf"Error [ERR_MODULE_NOT_FOUND]: Cannot find module 'C:\Users\me\_npx\{COPY}\node_modules\sdk\a.js' imported from x"
    f = checkup.explain_stderr(text, checkup.Server("s", [], command="npx"), "it exits")
    assert r"can't find `sdk\a.js`" in f.problem and f.npx_copy == COPY
