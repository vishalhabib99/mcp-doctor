#!/usr/bin/env python3
"""Recheck the tools on the /python-tools/ page: does a fresh install still
crash, and does the page's command still start it?

Prints a table, adds it to the GitHub job summary, and writes the details to
the JSON file named on the command line. It never edits the page.

This runs other people's code, so CI runs it with read-only permission and no
secrets. A download or network problem says nothing about a tool, so it's
"couldn't tell", never a failure.
"""

from __future__ import annotations

import concurrent.futures
import ctypes.util
import datetime
import json
import os
import platform
import re
import shlex
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

PYTHON = "3.15"  # the fresh install; every tool on the page crashed on this one
TIMEOUT = 300  # seconds for each command, downloads included

# `fix` and `error` are quoted from the page; tests/test_python_tools.py keeps them the same.
# `only_without`: a system library that hides the crash. With it, a normal start proves nothing.
TOOLS = [
    {"name": "thefuck", "exe": "thefuck", "error": "No module named 'distutils'",
     "fix": "uv tool install --python 3.11 thefuck"},
    {"name": "pgcli", "exe": "pgcli", "error": "no pq wrapper available", "only_without": "pq",
     "fix": "uv tool install --with 'psycopg[binary]' pgcli"},
    {"name": "shell-gpt", "exe": "sgpt", "error": "No module named 'click'",
     "fix": "uv tool install --with click shell-gpt"},
    {"name": "hug", "exe": "hug", "error": "No module named 'cgi'",
     "fix": "uv tool install --python 3.11 hug"},
    {"name": "oterm", "exe": "oterm", "error": "is newer than PyO3's maximum supported version",
     "fix": "uv tool install --python 3.14 oterm"},
    {"name": "pyatv", "exe": "atvremote", "error": "There is no current event loop",
     "fix": "uv tool install --python 3.13 pyatv"},
]

WORKS, STARTS, HIDDEN, FIX_FAILS, UNKNOWN = (
    "crashes, and the fix works", "no longer crashes", "can't crash here: this machine has the library it needs",
    "the fix fails", "couldn't tell")

NETWORK = re.compile(
    r"failed to (fetch|download)|error sending request|dns error|temporary failure in name resolution"
    r"|connection (refused|reset|closed)|network is unreachable|operation timed out|request timed out"
    r"|HTTP status (server error|client error \(429)|no space left on device", re.I)
ERROR_LINE = re.compile(r"^\s*((?:\w+\.)*\w*(?:Error|Exception)\b.*|error: .*)$", re.M)


def run(command: list[str], env: dict[str, str], cwd: str) -> tuple[int | None, str]:
    """(exit code, output); the code is None if it couldn't run or ran out of time."""
    with tempfile.TemporaryFile() as out:
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                       env=env, cwd=cwd, start_new_session=True)
        except OSError as error:
            return None, str(error)
        try:
            code = process.wait(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            code = None
            os.killpg(process.pid, signal.SIGKILL)  # what uv started, too
            process.wait()
        out.seek(0)
        return code, out.read().decode(errors="replace")


def judge(code: int | None, output: str) -> str:
    """'starts', 'crashes' or 'unknown' for one --help run."""
    # atvremote prints its help and then exits with 1, so the code alone isn't enough.
    if code == 0 or (code is not None and re.search(r"^usage:", output, re.I | re.M) and "Traceback (most recent" not in output):
        return "starts"
    # sgpt asks for an API key before anything else, and there's nobody here to answer.
    if last_error(output).startswith("EOFError"):
        return "starts"
    if code is None or NETWORK.search(output):
        return "unknown"
    return "crashes"


def verdict(fresh: str, fixed: str, hidden: bool = False) -> str:
    if fresh == "starts" and not hidden:
        return STARTS
    if fixed == "crashes":
        return FIX_FAILS
    if (fresh, fixed) == ("starts", "starts"):
        return HIDDEN
    return WORKS if (fresh, fixed) == ("crashes", "starts") else UNKNOWN


def last_error(output: str, expected: str = "") -> str:
    """The line that says what went wrong: the one with the page's error, if it's there."""
    lines = [line for line in output.splitlines() if expected and expected in line] or ERROR_LINE.findall(output) or [line for line in output.splitlines() if line.strip()] or [""]
    return re.sub(r"[^\x20-\x7e]+", " ", lines[-1]).strip()[:200]


def check(tool: dict[str, str], python_dir: str) -> dict:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR") if k in os.environ}
        env.update(UV_CACHE_DIR=f"{tmp}/cache", UV_TOOL_DIR=f"{tmp}/tools", UV_TOOL_BIN_DIR=f"{tmp}/bin",
                   UV_PYTHON_INSTALL_DIR=python_dir, UV_PYTHON_PREFERENCE="only-managed",
                   # A fix that names no Python is tried on the one that crashed, not on whichever
                   # another tool just downloaded. A fix's own --python wins over this.
                   UV_PYTHON=PYTHON, UV_NO_PROGRESS="1",
                   DO_NOT_TRACK="1", BROWSER="/bin/false")
        code, output = run(["uvx", "--python", PYTHON, "--from", tool["name"], tool["exe"], "--help"], env, tmp)
        fresh = {"result": judge(code, output), "code": code}
        if fresh["result"] != "starts":
            fresh.update(error=last_error(output, tool["error"]), same_error=tool["error"] in output)

        code, output = run(shlex.split(tool["fix"]), env, tmp)
        if code == 0:
            code, output = run([f"{tmp}/bin/{tool['exe']}", "--help"], env, tmp)
            fixed = {"result": judge(code, output), "code": code}
        else:  # an install that failed can't have started, whatever it printed
            fixed = {"result": "unknown" if judge(code, output) == "unknown" else "crashes", "code": code}
        if fixed["result"] != "starts":
            fixed["error"] = last_error(output)
        _, listed = run(["uv", "tool", "list"], env, tmp)
    hidden = "only_without" in tool and ctypes.util.find_library(tool["only_without"]) is not None
    version = re.search(rf"^{re.escape(tool['name'])} v(\S+)", listed, re.M)
    return {"name": tool["name"], "version": version.group(1) if version else None, "fix": tool["fix"],
            "verdict": verdict(fresh["result"], fixed["result"], hidden), "fresh": fresh, "fixed": fixed}


def table(rows: list[dict], where: str) -> str:
    def cell(text: str) -> str:
        return "`" + text.replace("`", "'").replace("|", "/") + "`" if text else ""

    lines = [f"Checked {where}. Only `--help` was run.", "",
             f"| Tool | Result | Fresh install on Python {PYTHON} | With the page's command |", "|---|---|---|---|"]
    for row in rows:
        fresh, fixed = row["fresh"], row["fixed"]
        first = f"{fresh['result']} {cell(fresh.get('error', ''))}".strip()
        if fresh["result"] == "crashes" and not fresh["same_error"]:
            first += " (not the error on the page)"
        lines.append(f"| {row['name']} {row['version'] or ''} | {row['verdict']} | {first} "
                     f"| {fixed['result']} {cell(fixed.get('error', ''))} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    python_dir = subprocess.run(["uv", "python", "dir"], stdout=subprocess.PIPE, text=True, check=True).stdout.strip()
    with concurrent.futures.ThreadPoolExecutor(len(TOOLS)) as pool:
        rows = list(pool.map(lambda tool: check(tool, python_dir), TOOLS))
    uv = subprocess.run(["uv", "--version"], stdout=subprocess.PIPE, text=True, check=True).stdout.split()[1]
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    text = table(rows, f"{today} on {platform.system()} {platform.machine()} with uv {uv}")
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(text)
    if sys.argv[1:]:
        Path(sys.argv[1]).write_text(json.dumps(
            {"checked": today, "system": platform.platform(), "uv": uv, "python": PYTHON, "tools": rows}, indent=1) + "\n")
    for row in rows:
        if row["verdict"] not in (WORKS, HIDDEN):
            print(f"::warning title=Python tools page::{row['name']}: {row['verdict']}")
    return 1 if any(row["verdict"] == FIX_FAILS for row in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
