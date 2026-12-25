"""`mcp-doctor revive TOOL`: find a way to start a Python command-line tool that crashes.

It runs `uvx TOOL --help`. When that crashes, the error picks the next thing to try: an older
Python, or a package the tool forgot to ask for. Nothing is installed for good unless you say yes.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass

from mcp_doctor import checkup

MAX_STEPS = 7
PYTHONS = (14, 13, 12, 11, 10)

# Modules that left the standard library -> the last Python 3 minor that has them.
_REMOVED = {
    **dict.fromkeys(("asynchat", "asyncore", "distutils", "imp", "smtpd"), 11),
    **dict.fromkeys((
        "aifc", "audioop", "cgi", "cgitb", "chunk", "crypt", "imghdr", "lib2to3", "mailcap", "msilib", "nis",
        "nntplib", "ossaudiodev", "pipes", "sndhdr", "spwd", "sunau", "telnetlib", "uu", "xdrlib",
        "pyaudioop",  # what pydub falls back to when audioop is gone
    ), 12),
}

# Missing module -> the package that has it. Never guess this from the module's name: anyone can
# publish a package under a name that people are likely to be missing.
_PACKAGE = {
    "attr": "attrs", "click": "click", "packaging": "packaging", "pkg_resources": "setuptools<81",
    "psycopg_binary": "psycopg[binary]", "requests": "requests", "six": "six",
    "typing_extensions": "typing_extensions", "yaml": "pyyaml",
}

_MISSING = re.compile(r"No module named '([\w.]+)'")
_SPEC = re.compile(r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)(\[[\w,.-]+\])?")


@dataclass
class Try:
    state: str  # "starts", "broken", "unsure" or "stop" (nothing to repair)
    why: str = ""
    text: str = ""


def _uvx(options: list[str], spec: str, command: str, *args: str) -> list[str]:
    # --isolated: a copy installed earlier with `uv tool install` would answer instead.
    return ["uvx", "--isolated", *options, "--from", spec, command, *args]


def _run(argv: list[str], timeout: float) -> tuple[int | None, str]:
    """(exit code or None when it didn't finish, everything it printed)."""
    env = checkup._child_env()
    program = shutil.which(argv[0], path=env.get("PATH")) or argv[0]
    proc = subprocess.Popen(
        [program, *argv[1:]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env=env, text=True, encoding="utf-8", errors="replace", start_new_session=os.name != "nt")
    try:
        out = proc.communicate(timeout=timeout)[0]
        return proc.returncode, out
    except subprocess.TimeoutExpired:
        return None, ""
    finally:
        if proc.poll() is None:
            checkup._stop(proc)


def read(code: int | None, text: str) -> Try:
    """What one `--help` run says about the tool."""
    if code is None:
        return Try("unsure", "it didn't finish in time")
    if code == 0:
        return Try("starts")
    if re.search(r"was not found in the package registry|no versions of", text):
        return Try("stop", "PyPI has no package with that name")
    if "does not provide any executables" in text:
        return Try("stop", "it's a library, with no command to run")
    if m := re.search(r"Failed to build `([^`]+)`", text):
        return Try("broken", f"`{m[1]}` can't be built on this Python", text)
    if "No solution found" in text:
        return Try("broken", "its requirements can't be met on this Python", text)
    crash = text.rpartition("Traceback (most recent call last)")[2] if "Traceback (most recent" in text else None
    if crash is None:
        # Some tools exit with an error after --help, or don't know it. uv's own errors start a line.
        return Try("unsure", _last(text)) if re.search(r"^error:", text, re.M) else Try("starts")
    errors = re.findall(r"^(\w[\w.]*(?:Error|Exception|Exit|Interrupt)\b.*)", crash, re.M)
    last = errors[-1] if errors else _last(crash)
    if last.startswith("EOFError"):
        return Try("starts", "it asked for input")
    return Try("broken", last, crash)


def _last(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else "no error message"


def next_step(found: Try, minor: int | None, added: list[str]) -> tuple[int | None, str | None] | None:
    """(Python minor to use, package to add) for the next attempt, or None when nothing is left to try."""
    missing = _MISSING.findall(found.text)
    if "can't be built" not in found.why:
        # The last one named is usually the one that stopped it, except where a library lists all it tried.
        for module in reversed(missing):
            top = module.partition(".")[0]
            cap = _REMOVED.get(top)
            if cap and (minor is None or minor > cap):
                return cap, None
            package = _PACKAGE.get(top)
            if package and package not in added:
                return minor, package
        if "requirements can't be met" not in found.why:
            return None
    lower = [m for m in PYTHONS if minor is None or m < minor]
    return (lower[0], None) if lower else None


def _options(minor: int | None, added: list[str]) -> list[str]:
    return (["--python", f"3.{minor}"] if minor else []) + [x for p in added for x in ("--with", p)]


def _command(spec: str, text: str) -> str | None:
    """The tool's command, when uv says it isn't named after the package."""
    if "executables are available" not in text:
        return None
    names = re.findall(r"^\s*- ([\w.-]+)", text.partition("executables are available")[2], re.M)
    return min(names, key=lambda n: (n not in spec, len(n))) if names else None


def _versions(spec: str, options: list[str], timeout: float) -> tuple[str | None, str | None, str]:
    """(version that ran, latest on PyPI, the Python the latest needs). A package that may come
    from a private index is never looked up."""
    name = _SPEC.fullmatch(spec)[1]
    code, out = _run(_uvx(options, spec, "python", "-c",
                          f"import importlib.metadata as m; print('version=' + m.version({name!r}))"), timeout)
    m = re.search(r"^version=(\S+)", out, re.M) if code == 0 else None
    server = checkup.Server(name, ["uvx"], command="uvx", args=[spec])
    if not m or not checkup._uvx_package(server, checkup._child_env()):
        return (m and m[1]), None, ""
    try:
        info = checkup._pypi_latest(name)["info"]
        return m[1], info["version"], info.get("requires_python") or ""
    except (OSError, ValueError, KeyError, TypeError):
        return m[1], None, ""


def find(spec: str, timeout: float, say=lambda line: None):
    """(last Try, options, command, version, latest). Tries until the tool starts or nothing is left."""
    minor, added, command = None, [], _SPEC.fullmatch(spec)[1]
    found = Try("broken")
    for _ in range(MAX_STEPS):
        options = _options(minor, added)
        code, text = _run(_uvx(options, spec, command, "--help"), timeout)
        if other := _command(spec, text):
            command = other
            code, text = _run(_uvx(options, spec, command, "--help"), timeout)
        found = read(code, text)
        if found.state == "starts":
            version, latest, needs = _versions(spec, options, timeout)
            # uv takes an old release when the newest one doesn't allow this Python.
            cap = re.search(r"<\s*3\.(\d+)", needs)
            if version and latest and version != latest and cap and (minor or 99) >= int(cap[1]) > PYTHONS[-1]:
                say(f"{version} starts, but the latest is {latest}, which needs an older Python")
                minor = int(cap[1]) - 1
                continue
            return found, options, command, version, latest
        if found.state != "broken":
            break
        say(f"{' '.join(options) or 'as is'}: {found.why}")
        step = next_step(found, minor, added)
        if step is None:
            break
        minor, package = step
        added += [package] if package else []
    return found, None, command, None, None


def _quote(argv: list[str]) -> str:
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="mcp-doctor revive",
        description="Get a Python command-line tool that crashes on start to run: tries older Pythons and "
                    "missing packages, and gives you the command that works.")
    parser.add_argument("tool", help="the tool's name on PyPI, like thefuck")
    parser.add_argument("--timeout", type=float, default=180, help="seconds for each try (default 180)")
    parser.add_argument("--yes", action="store_true", help="install the working version without asking")
    args = parser.parse_args(argv)
    if not _SPEC.fullmatch(args.tool):
        parser.error("give a plain PyPI name, like thefuck or black[jupyter]")
    if not shutil.which("uvx"):
        print("uv isn't installed. " + checkup._install_hint("uvx").capitalize(), file=sys.stderr)
        return 2
    print(f"Trying {args.tool}. This runs its --help, and may download other Python versions.")
    try:
        found, options, command, version, latest = find(args.tool, args.timeout, lambda line: print(f"  {line}"))
    except KeyboardInterrupt:
        print("\nStopped. Nothing was installed.", file=sys.stderr)
        return 130
    if found.state != "starts":
        print({"stop": "Nothing to repair: ", "unsure": "Can't tell: "}.get(found.state, "Not repaired: ") + found.why)
        return 1
    install = ["uv", "tool", "install", *options, args.tool]
    shown = f"{args.tool} {version}" if version else args.tool
    print(f"{'WORKS' if options else 'OK'}  {shown} starts" + (" with this:" if options else " as is. Nothing to repair."))
    if version and latest and version != latest:
        print(f"  Note: the latest version is {latest}.")
    if not options:
        return 0
    print(f"\n  {_quote(install)}\n\nOnly --help was checked, so parts of it may still fail.")
    if not args.yes:
        if not sys.stdin.isatty():
            return 0
        try:
            if input(f"Install it now, so `{command}` works? [y/N] ").strip().lower() not in ("y", "yes"):
                return 0
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
    return subprocess.run(install, env=checkup._child_env()).returncode
