"""The fresh-install page names other people's packages, so what counts as failing is pinned here."""

import importlib.util
import json
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent.parent / "leaderboard" / "fresh-installs"
spec = importlib.util.spec_from_file_location("fresh_installs_run", HERE / "run.py")
run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run)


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
    "no answer to `initialize` in time",
    "it can't be installed: its dependencies conflict, or don't support this Python version",
    "it exits before answering: RuntimeError: login failed: ImportError",
])
def test_anything_a_setup_could_explain_is_unsettled(problem):
    assert run.settle([result("broken", problem)] * 2) == {"status": "unsettled"}


def test_one_good_start_wins_and_one_unclear_run_blocks_a_fail():
    assert run.settle([result("broken", OLD_SDK), result("ok", tools=4)]) == {"status": "starts", "tools": 4}
    assert run.settle([result("broken", OLD_SDK), result("broken", "no answer to `initialize` in time")])["status"] == "unsettled"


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
