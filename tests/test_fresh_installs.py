"""The fresh-install page names other people's packages, so what counts as failing is pinned here."""

import importlib.util
import json
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent.parent / "leaderboard" / "fresh-installs"
spec = importlib.util.spec_from_file_location("fresh_installs_run", HERE / "run.py")
run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run)
spec = importlib.util.spec_from_file_location("fresh_installs_build", HERE / "build.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)


def result(status, problem=None, tools=None):
    return {"status": status, "tools": tools, "problems": [{"problem": problem, "fix": ""}] if problem else []}


OLD_SDK = "it was written for mcp 1.x but got mcp 2.x, so it crashes on start"


@pytest.mark.parametrize("problem", [
    OLD_SDK,
    "the Python package `logfire.experimental.query_client` is missing",
    "it can't be installed: it needs pglast==7.2.0, which doesn't exist",
    "it exits before answering: ImportError: cannot import name 'x' from 'pydantic' (/tmp/a/b.py)",
])
def test_a_fault_in_the_package_fails(problem):
    got = run.settle([result("broken", problem)] * 2)
    assert got["status"] == "fails" and "/tmp" not in got["reason"]


@pytest.mark.parametrize("problem", [
    "it needs a setting it didn't get: Error: API_KEY is required",
    "it can't be installed: it needs Python 3.14 or newer",
    "no answer to `initialize` in time",
    "it can't be installed: its dependencies conflict, or don't support this Python version",
    "it exits before answering: RuntimeError: login failed: ImportError",
])
def test_anything_a_setup_could_explain_is_unsettled(problem):
    assert run.settle([result("broken", problem)] * 2) == {"status": "unsettled"}


def test_one_good_start_wins_and_one_unclear_run_blocks_a_fail():
    assert run.settle([result("broken", OLD_SDK), result("ok", tools=4)]) == {"status": "starts", "tools": 4}
    assert run.settle([result("broken", OLD_SDK), result("broken", "no answer to `initialize` in time")])["status"] == "unsettled"


def test_a_python_the_package_does_not_support_is_not_counted_either_way():
    old, older = (result("broken", f"it can't be installed: it needs Python 3.{n} or newer") for n in (14, 13))
    assert run.settle([older, result("broken", OLD_SDK)])["status"] == "fails"  # postgres-mcp
    assert run.settle([older, old]) == {"status": "unsettled"}  # windows-mcp
    assert run.settle([older, result("broken", "no answer to `initialize` in time")])["status"] == "unsettled"


def test_the_list_has_50_different_servers_and_no_real_keys():
    servers = json.loads((HERE / "servers.json").read_text())
    assert len({s["name"] for s in servers}) == len(servers) == 50
    for s in servers:
        for key, value in s.get("env", {}).items():
            assert value in ("not-a-real-key", "https://example.invalid", "x", "us-east-1"), key


def test_installed_reports_what_was_resolved_not_the_latest(monkeypatch):
    def fake(cmd, **kwargs):
        assert cmd[:5] == ["uvx", "--python", "3.13", "--from", "postgres-mcp"]
        return run.subprocess.CompletedProcess(cmd, 0, stdout='["0.1.0", "2.4.1"]\n')
    monkeypatch.setattr(run.subprocess, "run", fake)
    assert run.installed({"name": "postgres-mcp"}, "3.13") == {"installed": "0.1.0", "mcp": "2.4.1"}


@pytest.mark.parametrize("stdout", ["", "[null, null]"])
def test_an_unknown_version_is_left_out(monkeypatch, stdout):
    monkeypatch.setattr(run.subprocess, "run", lambda cmd, **k: run.subprocess.CompletedProcess(cmd, 1, stdout=stdout))
    assert run.installed({"name": "x"}, "3.13") == {}


def test_a_dotted_package_name_is_matched(monkeypatch, tmp_path):
    # awslabs.aws-api-mcp-server is listed as awslabs-aws-api-mcp-server.
    info = tmp_path / "awslabs_thing-1.2.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: awslabs.thing\nVersion: 1.2\n")
    real = run.subprocess.run
    monkeypatch.setattr(run.subprocess, "run", lambda cmd, **k: real(
        [run.sys.executable, *cmd[cmd.index("-c"):]], stdout=k["stdout"], text=True, env={**k["env"], "PYTHONPATH": str(tmp_path)}))
    assert run.installed({"name": "awslabs-thing"}, "3.13")["installed"] == "1.2"


DATA = {"checked": "2026-12-24", "servers": [
    {"name": "good", "downloads": 9000, "status": "starts", "tools": 1200, "version": "2.0", "installed": "2.0"},
    {"name": "awslabs.old", "downloads": 8000, "status": "starts", "tools": 3, "version": "9.5", "installed": "3.5", "python": "3.12"},
    {"name": "bad", "downloads": 7000, "status": "fails", "reason": "it crashes on start: <b>x</b>", "version": "1.0",
     "since": "2026-12-23", "link": "https://github.com/o/bad/issues/1"},
    {"name": "maybe", "downloads": 6000, "status": "unsettled", "version": None},
]}


def test_the_page_holds_the_results_without_a_script():
    html = build.page((HERE / "index.html").read_text(), DATA)
    assert "<title>1 of the 4 most-downloaded Python MCP servers fails on a fresh install</title>" in html
    assert "<!--" not in html and "<script" not in html
    assert '<tr id="awslabs-old"><td><a href="#awslabs-old">awslabs.old</a>' in html
    assert "3.5 (old version on Python 3.12, latest is 9.5)" in html
    assert "1,200" in html and "December 23, 2026" in html and ">Reported</a>" in html
    assert "<b>x</b>" not in html and "&lt;b&gt;x&lt;/b&gt;" in html


def test_every_server_has_its_own_link():
    names = [build.anchor(s["name"]) for s in json.loads((HERE / "servers.json").read_text())]
    assert len(set(names)) == len(names)


def test_the_preview_image_has_the_size_the_page_promises(tmp_path):
    image = pytest.importorskip("PIL.Image")
    build.card(DATA, tmp_path / "card.png")
    assert image.open(tmp_path / "card.png").size == (1200, 630)


def test_every_crash_checkup_can_name_is_still_counted_as_the_packages_fault():
    from mcp_doctor import checkup

    server = checkup.Server("s", ["x"], command="uvx")
    for text in ("ModuleNotFoundError: No module named 'mcp.server.fastmcp'",
                 "ImportError: cannot import name 'eval_type_backport' from 'pydantic._internal._typing_extra' (/x.py)"):
        assert run.PACKAGE_FAULT.search(checkup.explain_stderr(text, server, "it exits before answering").problem)


@pytest.mark.parametrize("code, added, expected", [
    (0, ["--with", "mcp<2"], ["--with", "mcp<2"]), (1, [], None), (1, ["--with", "mcp<2"], None), (0, [], None)])
def test_a_repair_counts_only_when_the_real_command_got_it_working(monkeypatch, code, added, expected):
    def fake(command, **kwargs):
        path = Path(command[command.index("--config") + 1])
        data = json.loads(path.read_text())
        data["mcpServers"]["s"]["args"][:0] = added
        path.write_text(json.dumps(data))
        return run.subprocess.CompletedProcess(command, code)
    monkeypatch.setattr(run.subprocess, "run", fake)
    assert run.repair({"name": "s"}, "3.13") == expected


def test_the_page_shows_only_repairs_that_worked():
    fails = [dict(DATA["servers"][2], name=n, repair=r) for n, r in (("a", ["--with", "mcp<2"]), ("b", None))]
    html = build.page((HERE / "index.html").read_text(), {**DATA, "servers": fails})
    assert "1 of these 2 starts again" in html and html.count('class="repair"') == 1
    assert "&quot;--with&quot;, &quot;mcp&lt;2&quot;" in html
    assert "start again" not in build.page((HERE / "index.html").read_text(), DATA)
