"""--sarif: findings in the format GitHub code scanning reads."""

import ast
import json
from pathlib import Path

import pytest
import yaml

from mcp_doctor.analyzer import analyze_repo
from mcp_doctor.cli import main
from mcp_doctor.sarif import RULES, render_sarif, unplaced

ROOT = Path(__file__).resolve().parent.parent

SERVER = '''import subprocess
import requests
import yaml
from mcp.server.fastmcp import FastMCP
mcp = FastMCP("x")

@mcp.tool()
def search(query: str, limit: int = None) -> str:
    """Search notes.

    Args:
        query: text to find.
        limit: max results.
    """
    subprocess.run(query, shell=True)
    requests.get(query)
    yaml.load(query)
    return query

if __name__ == "__main__":
    mcp.run()
'''


def _write(folder: Path, server: str = SERVER) -> Path:
    src = folder / "src" / "my server"
    src.mkdir(parents=True)
    (src / "server.py").write_text(server, encoding="utf-8")
    (folder / "requirements.txt").write_text("mcp<2\nrequests\n", encoding="utf-8")
    return folder


def _run(folder: Path) -> dict:
    return json.loads(render_sarif(analyze_repo(folder), folder, "1.2.3"))["runs"][0]


def _places(run: dict) -> dict:
    out = {}
    for r in run["results"]:
        place = r["locations"][0]["physicalLocation"]
        out.setdefault(r["ruleId"], []).append((place["artifactLocation"]["uri"], place["region"]["startLine"]))
    return out


def test_each_finding_has_its_own_path_and_line(tmp_path):
    places = _places(_run(_write(tmp_path)))
    server = "src/my%20server/server.py"
    line = {text: n for n, text in enumerate(SERVER.splitlines(), start=1)}
    assert places["dangerous_exec"] == [(server, line["    subprocess.run(query, shell=True)"])]
    assert places["ssrf"] == [(server, line["    requests.get(query)"])]
    assert places["unsafe_deserialization"] == [(server, line["    yaml.load(query)"])]
    assert places["unpinned_dependency"] == [("requirements.txt", 2)]
    assert places["none_default_type"][0][0] == server


def test_paths_start_at_the_top_of_the_git_repo(tmp_path):
    (tmp_path / ".git").mkdir()
    folder = _write(tmp_path / "servers" / "notes")
    assert _places(_run(folder))["unpinned_dependency"] == [("servers/notes/requirements.txt", 2)]


def test_a_git_worktree_has_a_file_named_dot_git(tmp_path):
    (tmp_path / ".git").write_text("gitdir: elsewhere\n")
    folder = _write(tmp_path / "notes")
    assert _places(_run(folder))["unpinned_dependency"] == [("notes/requirements.txt", 2)]


def test_message_does_not_repeat_the_place(tmp_path):
    results = {r["ruleId"]: r for r in _run(_write(tmp_path))["results"]}
    assert results["dangerous_exec"]["message"]["text"].startswith("Calls a dynamic-execution")
    assert results["dangerous_exec"]["level"] == "error"
    assert results["ssrf"]["level"] == "warning"
    assert results["none_default_type"]["message"]["text"].startswith("search: limit defaults to None")


def test_mcp_2_finding_points_at_the_import(tmp_path):
    (tmp_path / "server.py").write_text(SERVER)
    (tmp_path / "requirements.txt").write_text("mcp>=1.6\n")
    run = _run(tmp_path)
    assert _places(run)["sdk_v2"] == [("server.py", 4)]
    text = next(r for r in run["results"] if r["ruleId"] == "sdk_v2")["message"]["text"]
    assert text.startswith("`")


def test_package_json_finding_points_at_the_right_entry(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps(
        {"overrides": {"zod": "3.0.0"}, "dependencies": {"a": "^1.0.0", "zod": "*"}}, indent=2))
    lines = (tmp_path / "package.json").read_text().splitlines()
    assert _places(_run(tmp_path))["unpinned_dependency"] == [("package.json", lines.index('    "zod": "*"') + 1)]


def test_rules_match_results(tmp_path):
    run = _run(_write(tmp_path))
    rules = run["tool"]["driver"]["rules"]
    assert run["tool"]["driver"]["version"] == "1.2.3"
    assert len({r["id"] for r in rules}) == len(rules)
    for result in run["results"]:
        assert rules[result["ruleIndex"]]["id"] == result["ruleId"]
    tags = {r["id"]: r["properties"]["tags"] for r in rules}
    assert "security" in tags["dangerous_exec"]
    assert "security" not in tags["none_default_type"]


def test_paths_name_no_base_the_file_does_not_define(tmp_path):
    # A reader other than GitHub can't resolve a uriBaseId that the run doesn't define.
    run = _run(_write(tmp_path))
    for result in run["results"]:
        assert set(result["locations"][0]["physicalLocation"]["artifactLocation"]) == {"uri"}


def test_errors_come_first(tmp_path):
    levels = [r["level"] for r in _run(_write(tmp_path))["results"]]
    assert levels == sorted(levels, key=lambda level: level != "error")
    assert set(levels) == {"error", "warning"}


def test_findings_with_no_file_are_counted_not_placed(tmp_path):
    folder = _write(tmp_path)
    report = analyze_repo(folder)
    missing = {i.check for i in report.repo_issues if not i.file}
    assert {"readme", "license", "tests"} <= missing
    assert unplaced(report) == len([i for i in report.repo_issues if not i.file])
    assert not missing & set(_places(_run(folder)))


def test_clean_repo_gives_an_empty_result_list(tmp_path):
    run = _run(tmp_path)
    assert run["results"] == []
    assert run["tool"]["driver"]["rules"] == []


def test_every_check_has_a_rule():
    checks = set()
    for path in (ROOT / "mcp_doctor").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or getattr(node.func, "id", "") not in ("ToolIssue", "RepoIssue"):
                continue
            has_file = node.func.id == "ToolIssue" or any(k.arg == "file" for k in node.keywords)
            if has_file:
                checks.add(ast.literal_eval(node.args[3 if node.func.id == "ToolIssue" else 0]))
    assert checks == set(RULES)


def test_cli_prints_only_sarif_on_stdout(tmp_path, capsys):
    assert main([str(_write(tmp_path)), "--sarif"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["version"] == "2.1.0"
    assert "aren't in the SARIF output" in err


def test_cli_keeps_the_score_gate(tmp_path, capsys):
    assert main([str(_write(tmp_path)), "--sarif", "--fail-under", "100"]) == 1
    json.loads(capsys.readouterr().out)


def test_cli_takes_one_format(tmp_path):
    with pytest.raises(SystemExit) as e:
        main([str(tmp_path), "--sarif", "--json"])
    assert e.value.code == 2


def test_action_writes_the_file_before_any_gate():
    action = yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))
    assert action["inputs"]["sarif-file"]["default"] == ""
    audit = next(s for s in action["runs"]["steps"] if s.get("id") == "audit")
    assert audit["env"]["SARIF_FILE"] == "${{ inputs.sarif-file }}"
    assert audit["run"].index("--sarif") < audit["run"].index("gate_failed")
