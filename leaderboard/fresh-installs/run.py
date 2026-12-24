#!/usr/bin/env python3
"""Install the most-downloaded Python MCP servers fresh, start each one with
`mcp-doctor checkup`, and write fresh-installs/data.json for the public page.

This runs other people's code, so CI runs it in a job with read-only permission
and no secrets, and passes the servers a minimal environment.

"fails" is a claim about someone else's package, so it needs a cause that no
account or setting could explain, on every Python version tried that it supports. Anything else
that doesn't start is "unsettled".

servers.json is the 50 most-downloaded PyPI packages with "mcp" in the name
(hugovk/top-pypi-packages, 2026-12-01), after removing SDKs, clients and
frameworks by hand. `exe`, `args` and `env` are what a server needs to start.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
LIVE = "https://vishalhabib99.github.io/mcp-doctor/fresh-installs/data.json"
PYTHONS = ("3.12", "3.13")
# Says nothing about the package: this Python is just older than the ones it supports.
OLD_PYTHON = re.compile(r"^it can't be installed: it needs Python \d")
# Causes that are the package's own, whatever the user's setup.
PACKAGE_FAULT = re.compile(
    r"^it was written for mcp 1\.x|^it uses an older mcp that doesn't work with pydantic|^the Python package `|^it can't be installed: it needs "
    r"|^it exits before answering: (ImportError|ModuleNotFoundError|AttributeError)\b")


def config(servers: list[dict], python: str) -> dict:
    return {"mcpServers": {s["name"]: {
        "command": "uvx",
        "args": ["--python", python, "--from", s["name"], s.get("exe", s["name"]), *s.get("args", [])],
        "env": s.get("env", {}),
    } for s in servers}}


def checkup(servers: list[dict], python: str, timeout: int) -> dict[str, dict]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "mcp.json"
        path.write_text(json.dumps(config(servers, python)))
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR") if k in os.environ}
        env.update(DO_NOT_TRACK="1", BROWSER="/bin/false")
        done = subprocess.run(
            [sys.executable, "-m", "mcp_doctor.cli", "checkup", "--config", str(path), "--json", "--timeout", str(timeout)],
            stdout=subprocess.PIPE, text=True, env=env, cwd=tmp)
    return {r["name"]: r for r in json.loads(done.stdout)}


def installed(server: dict, python: str) -> dict:
    """The versions a fresh install really resolves to. uvx can fall back to an
    older release without saying so, so PyPI's latest isn't proof of what ran."""
    code = ("import importlib.metadata as m, json, re, sys\n"
            "have = {re.sub('[-_.]+', '-', d.metadata['Name']).lower(): d.version for d in m.distributions()}\n"
            "print(json.dumps([have.get(n) for n in sys.argv[1:]]))")
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR") if k in os.environ}
    try:
        done = subprocess.run(
            ["uvx", "--python", python, "--from", server["name"], "python", "-c", code, server["name"], "mcp"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env, timeout=180)
        version, sdk = json.loads(done.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    return {k: v for k, v in (("installed", version), ("mcp", sdk)) if v}


def settle(runs: list[dict]) -> dict:
    """One verdict from a server's result on each Python version."""
    started = next((r for r in runs if r["status"] in ("ok", "warning")), None)
    if started:
        return {"status": "starts", "tools": started["tools"]}
    runs = [r for r in runs if not (r["problems"] and OLD_PYTHON.search(r["problems"][0]["problem"]))]
    problems = [r["problems"][0] for r in runs if r["problems"]]
    if runs and len(problems) == len(runs) and all(r["status"] == "broken" for r in runs) and all(
            PACKAGE_FAULT.search(p["problem"]) for p in problems):
        # The last run is the newest Python. Paths in a traceback are noise.
        reason = re.sub(r"\s*\(/[^)]*\)?", "", problems[-1]["problem"])
        return {"status": "fails", "reason": reason.replace("it exits before answering: ", "it crashes on start: ")}
    return {"status": "unsettled"}


def repair(server: dict, python: str) -> list[str] | None:
    """The options `checkup --fix` adds to get this server started, or None. Runs the real command."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "mcp.json"
        before = config([server], python)
        path.write_text(json.dumps(before))
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR") if k in os.environ}
        env.update(DO_NOT_TRACK="1", BROWSER="/bin/false", XDG_STATE_HOME=tmp)
        try:
            done = subprocess.run(
                [sys.executable, "-m", "mcp_doctor.cli", "checkup", "--config", str(path), "--fix", "--yes", "--timeout", "120"],
                stdout=subprocess.DEVNULL, env=env, cwd=tmp, timeout=600)
            args = json.loads(path.read_text())["mcpServers"][server["name"]]["args"]
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            return None
    old = before["mcpServers"][server["name"]]["args"]
    return args[:len(args) - len(old)] or None if done.returncode == 0 else None


def fetch(url: str):
    try:
        with urllib.request.urlopen(url, timeout=15) as response:
            return json.load(response)
    except (OSError, ValueError):
        return None


def main() -> int:
    servers = json.loads((HERE / "servers.json").read_text())
    if sys.argv[1:]:
        servers = [s for s in servers if s["name"] in sys.argv[1:]]
    runs: dict[str, list[dict]] = {s["name"]: [] for s in servers}
    left = servers
    for python in PYTHONS:  # a server that started once doesn't need the next Python
        for name, result in checkup(left, python, timeout=120).items():
            runs[name].append(result)
        left = [s for s in left if runs[s["name"]][-1]["status"] not in ("ok", "warning")]
        if not left:
            break
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    before = {r["name"]: r for r in (fetch(LIVE) or {}).get("servers", [])}
    rows = []
    for s in servers:
        row = {"name": s["name"], "downloads": s["downloads"], **settle(runs[s["name"]])}
        row["version"] = ((fetch(f"https://pypi.org/pypi/{s['name']}/json") or {}).get("info") or {}).get("version")
        # The newest Python tried for this server is the one its result came from.
        row["python"] = PYTHONS[len(runs[s["name"]]) - 1]
        row.update(installed(s, row["python"]))
        if row["status"] == "fails":
            old = before.get(s["name"], {})
            row["since"] = old.get("since", today) if old.get("status") == "fails" else today
            row.update({k: s[k] for k in ("note", "link") if k in s})
            row["repair"] = repair(s, row["python"])
        rows.append(row)
        print(f"{row['status']:<10} {row['name']} {row.get('installed')} (latest {row['version']}, mcp {row.get('mcp')})  {row.get('reason', '')}"
              + (f"  repair: {row['repair']}" if "repair" in row else ""))
        if row["status"] != "starts":  # what each Python said, to judge a result by hand
            for python, r in zip(PYTHONS, runs[s["name"]]):
                print(f"           {python}: {r['status']}: {'; '.join(p['problem'] for p in r['problems'])[:300]}")
    if not any(r["status"] == "starts" for r in rows):
        print("error: nothing started, so the run itself is broken; not writing results", file=sys.stderr)
        return 1
    (HERE / "data.json").write_text(json.dumps({"checked": today, "servers": rows}, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
