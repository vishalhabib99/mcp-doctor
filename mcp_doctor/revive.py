"""`mcp-doctor revive TOOL`: find a way to start a Python command-line tool that crashes.

It runs `uvx TOOL --help`. When that crashes, the error picks the next thing to try: an older
Python, or a package the tool forgot to ask for. Nothing is installed for good unless you say yes.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass

from mcp_doctor import checkup, thanks

NEWEST, OLDEST = 15, 9  # Python 3 minors: where to start when uv doesn't say, and where to stop
UNSUPPORTED = 10  # this Python 3 minor and older no longer get security fixes (3.10 ended in October 2026)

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

# Names that left a standard library module -> the last Python 3 minor that has them.
_REMOVED_NAMES = {
    ("collections", r"[A-Z]\w*"): 9,  # they live in collections.abc now
    ("inspect", "getargspec|formatargspec"): 10,
    ("asyncio", "coroutine"): 10,
    ("configparser", "SafeConfigParser"): 11,
    ("pkgutil", "ImpImporter|ImpLoader"): 11,
    ("locale", "format"): 11,
    ("ssl", "wrap_socket"): 11,
    ("ast", "Str|Num|Bytes|NameConstant|Ellipsis"): 13,
    ("pkgutil", "find_loader|get_loader"): 13,
}
_REMOVED_ERRORS = [
    *((re.compile(rf"module '{module}' has no attribute '(?:{names})'|cannot import name '(?:{names})' from '{module}'"), last)
      for (module, names), last in _REMOVED_NAMES.items()),
    (re.compile(r"'\w*ConfigParser' object has no attribute 'readfp'"), 11),
    (re.compile(r"There is no current event loop in thread 'MainThread'"), 13),  # it used to make one
]
_MISSING = re.compile(r"No module named '([\w.]+)'")
_SPEC = re.compile(r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)(\[[\w,.-]+\])?")


@dataclass
class Try:
    state: str  # "starts", "broken" (worth another try), "failed", "nothing" (to repair) or "unsure"
    why: str = ""
    text: str = ""


@dataclass
class Result:
    found: Try
    options: list[str]
    command: str = ""
    version: str = ""
    minor: int | None = None  # the Python 3 minor it ran on
    uvx_fails: bool = False  # it starts once installed, but not through uvx


def _env() -> dict[str, str]:
    env = checkup._child_env()
    for name in ("FORCE_COLOR", "CLICOLOR_FORCE", "PY_COLORS"):
        env.pop(name, None)
    # Colored errors would hide the words looked for below. And writing to a file, Windows Python
    # defaults to a character set that makes a tool crash on a check mark it could show on screen.
    return {**env, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8"}


def _program(name: str) -> str | None:
    """Our own virtualenv is off the child's PATH, but uv may be installed only there."""
    return shutil.which(name, path=_env().get("PATH")) or shutil.which(name)


def _plain(text: str) -> str:
    """Without escape sequences and control characters: a package must not drive the user's terminal."""
    text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\\\)?|\x1b\[[0-?]*[ -/]*[@-~]", "", text.replace("\r\n", "\n"))
    return "".join(c for c in text if c in "\n\t" or c.isprintable())


def _run(argv: list[str], timeout: float, extra: dict[str, str] | None = None) -> tuple[int | None, str]:
    """(exit code or None when it didn't finish, everything it printed). Leaves nothing running."""
    # A file, not a pipe: a process the tool leaves behind would hold a pipe open.
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen([_program(argv[0]) or argv[0], *argv[1:]], stdin=subprocess.DEVNULL, stdout=out,
                                stderr=subprocess.STDOUT, env={**_env(), **(extra or {})}, start_new_session=os.name != "nt")
        code = None
        try:
            code = proc.wait(timeout)
        except subprocess.TimeoutExpired:
            pass
        finally:
            if os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            elif proc.poll() is None:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
            proc.wait()
        out.seek(0)
        return code, _plain(out.read().decode("utf-8", "replace"))


def _uvx(options: list[str], spec: str, command: str, *args: str) -> list[str]:
    # --isolated: a copy installed earlier with `uv tool install` would answer instead.
    return ["uvx", "--isolated", *options, "--from", spec, command, *args]


def _last(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:200] if lines else "no error message"


def _same(a: str, b: str) -> bool:
    return re.sub(r"[-_.]+", "-", a).lower() == re.sub(r"[-_.]+", "-", b).lower()


# Asks the installed package itself. A command by the same name on PATH or in a dependency isn't the tool.
_ASK = """
import importlib.metadata as m, json, sys
d = m.distribution(sys.argv[1])
c = {e.name for e in d.entry_points if e.group in ("console_scripts", "gui_scripts")}
c |= {f.name for f in d.files or () if f.parent.name in ("bin", "Scripts")}
print("mcp-doctor:" + json.dumps({"version": d.version, "commands": sorted(c), "minor": sys.version_info[1]}))
"""


def read_install(code: int | None, text: str, name: str) -> Try | dict:
    """What uv said about installing it, or what the package says about itself."""
    if code == 0 and (m := re.search(r"^mcp-doctor:(\{.*\})$", text, re.M)):
        return json.loads(m[1])
    if code is None:
        return Try("unsure", "installing it didn't finish in time")
    if re.search(r"network was disabled|error sending request|failed to fetch|could not connect|dns error", text, re.I):
        return Try("unsure", "uv couldn't reach the package index. Check your connection and try again")
    if m := re.search(r"[Bb]ecause (\S+) was not found in the package registry", text):
        if _same(m[1], name):
            return Try("nothing", "the package index has no package with that name")
        return Try("failed", f"it needs `{m[1]}`, which isn't in the package index")
    if m := re.search(r"Failed to build `([^`]+)`", text):
        return Try("broken", f"`{m[1]}` can't be built on this Python")
    if "No solution found" in text:
        return Try("broken", "its requirements can't be met on this Python", text)
    return Try("unsure", _last(text))


def read_help(code: int | None, text: str) -> Try:
    """What one `--help` run says about the tool. Only a clear sign counts as a working tool."""
    if code is None:
        return Try("unsure", "`--help` didn't finish in time")
    if code == 0:
        return Try("starts")
    if code < 0 or code >= 128:
        return Try("broken", f"it crashed without a message (exit code {code})")
    if "Traceback (most recent call last)" in text:
        crash = text.rpartition("Traceback (most recent call last)")[2]
        errors = re.findall(r"^(\w[\w.]*(?:Error|Exception|Exit|Interrupt)\b.*)", crash, re.M)
        last = errors[-1][:200] if errors else _last(crash)
        return Try("starts") if last.startswith("EOFError") else Try("broken", last, crash)  # EOF: it asked for input
    if m := _MISSING.search(text) or re.search(r"^SyntaxError: .*", text, re.M):
        return Try("broken", m[0][:200], text)
    # Some tools exit with an error after printing their help, or don't know --help.
    if re.search(r"usage|options|arguments?\b|unrecogni[sz]ed|unknown|--help", text, re.I):
        return Try("starts")
    return Try("unsure", f"it stopped with exit code {code}: {_last(text)}")


def next_step(found: Try, minor: int, added: list[str]) -> tuple[int, str | None] | None:
    """(Python minor to use, package to add) for the next attempt, or None when nothing is left to try."""
    # The last one named is usually the one that stopped it, except where a library lists all it tried.
    for module in reversed(_MISSING.findall(found.text)):
        top = module.partition(".")[0]
        if minor > _REMOVED.get(top, 99):
            return _REMOVED[top], None
        if top in _PACKAGE and _PACKAGE[top] not in added:
            return minor, _PACKAGE[top]
    for error, last in _REMOVED_ERRORS:
        if minor > last and error.search(found.text):
            return last, None
    if "on this Python" not in found.why:
        return None
    newer = [int(m) for m in re.findall(r"Python\s*>=\s*3\.(\d+)", found.text) if int(m) > minor]
    if newer:
        return max(newer), None
    return (minor - 1, None) if minor > OLDEST else None


def _help_installed(options: list[str], spec: str, command: str, timeout: float) -> Try:
    """The same check on a real `uv tool install`, in a folder that is thrown away."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) if sys.version_info >= (3, 10) else tempfile.TemporaryDirectory() as folder:
        place = {"UV_TOOL_DIR": os.path.join(folder, "tools"), "UV_TOOL_BIN_DIR": os.path.join(folder, "bin")}
        code, text = _run(["uv", "tool", "install", *options, spec], timeout, place)
        program = shutil.which(command, path=place["UV_TOOL_BIN_DIR"])
        if code != 0 or not program:
            return Try("unsure", _last(text))
        return read_help(*_run([program, "--help"], timeout, place))


def _options(minor: int | None, added: list[str]) -> list[str]:
    return (["--python", f"3.{minor}"] if minor else []) + [x for p in added for x in ("--with", p)]


def find(spec: str, timeout: float, say=lambda line: None) -> Result:
    """Tries until the tool starts or nothing is left to try."""
    name = _SPEC.fullmatch(spec)[1]
    chosen: int | None = None  # None: the Python uv picks by itself
    added: list[str] = []
    tried = set()
    while True:
        options = _options(chosen, added)
        tried.add(tuple(options))
        about = read_install(*_run(_uvx(options, spec, "python", "-c", _ASK, name), timeout), name)
        minor, command, version = chosen, "", ""
        if isinstance(about, dict):
            minor, version, commands = about["minor"], about["version"], about["commands"]
            if not commands:
                return Result(Try("nothing", "it has no command of its own to run"), options)
            command = next((c for c in commands if _same(re.sub(r"\.exe$", "", c), name)), None) or min(
                commands, key=lambda c: (c not in name, len(c)))
            command = re.sub(r"\.exe$", "", command)
            found = read_help(*_run(_uvx(options, spec, command, "--help"), timeout))
            # uvx puts a line in front of a plain script, and some scripts can't have one there.
            if found.why.startswith("SyntaxError: from __future__ imports must occur"):
                installed = _help_installed(options, spec, command, timeout)
                if installed.state == "starts":
                    return Result(installed, options, command, version, minor, True)
        else:
            found = about
        result = Result(found, options, command, version, minor)
        if found.state != "broken":
            return result
        say(f"{' '.join(options) or 'as is'}: {found.why}")
        if minor is None:
            code, text = _run(["uvx", "--isolated", "python", "-c", "import sys; print('minor=%d' % sys.version_info[1])"], timeout)
            m = re.search(r"^minor=(\d+)", text, re.M)
            minor = int(m[1]) if m else NEWEST
        step = next_step(found, minor, added)
        if step is None:
            return result
        if step[1]:
            added.append(step[1])
        else:
            chosen = step[0]
        if tuple(_options(chosen, added)) in tried:
            return result


def _latest(spec: str) -> dict:
    """What PyPI says about the newest release. A package that may come from a private index is never looked up."""
    server = checkup.Server(spec, ["uvx"], command="uvx", args=[spec])
    if not checkup._uvx_package(server, checkup._child_env()):
        return {}
    try:
        info = checkup._pypi_latest(_SPEC.fullmatch(spec)[1])
        return info if isinstance(info, dict) else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def _quote(argv: list[str], windows: bool = os.name == "nt") -> str:
    if windows:  # cmd and PowerShell both read a bare < as a redirection
        return " ".join(f'"{a}"' if re.search(r"[^\w.=:/\\-]", a) else a for a in argv)
    return shlex.join(argv)


def _seconds(text: str) -> float:
    value = float(text)
    if not 0 < value <= 86400:
        raise ValueError
    return value


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="mcp-doctor revive",
        description="Get a Python command-line tool that crashes on start to run: tries older Pythons and "
                    "missing packages, and gives you the command that works.")
    parser.add_argument("tool", help="the tool's name on PyPI, like thefuck")
    parser.add_argument("--timeout", type=_seconds, default=180, help="seconds for each try (default 180)")
    parser.add_argument("--yes", action="store_true", help="install the working version without asking")
    args = parser.parse_args(argv)
    if not _SPEC.fullmatch(args.tool):
        parser.error("give a plain PyPI name, like thefuck or black[jupyter]")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # an error message can hold characters this terminal can't show
    if not _program("uvx") or not _program("uv"):
        print("uv isn't installed. " + checkup._install_hint("uvx").capitalize(), file=sys.stderr)
        return 2
    print(f"Trying {args.tool}. This runs its --help, and may download other Python versions.")
    try:
        result = find(args.tool, args.timeout, lambda line: print(f"  {line}", flush=True))
    except KeyboardInterrupt:
        print("\nStopped. Nothing was installed.", file=sys.stderr)
        return 130
    found, options = result.found, result.options
    if found.state != "starts":
        print({"nothing": "Nothing to repair: ", "unsure": "Can't tell: "}.get(found.state, "Not repaired: ") + found.why)
        return 1
    repaired = bool(options) or result.uvx_fails
    named = "" if _same(result.command, _SPEC.fullmatch(args.tool)[1]) else f" (its command is `{result.command}`)"
    print(f"{'WORKS' if repaired else 'OK'}  {args.tool} {result.version}{named} starts" + (" with this:" if repaired else " as is."))
    notes = []
    latest = _latest(args.tool)
    if latest.get("version") not in (None, result.version):
        needs = latest.get("requires_python") or ""
        low, high = re.search(r">=?\s*3\.(\d+)", needs), re.search(r"<\s*3\.(\d+)", needs)
        blocked = result.minor and ((low and int(low[1]) > result.minor) or (high and int(high[1]) <= result.minor))
        notes.append(f"this isn't the latest version, which is {latest['version']}" + (f" and needs Python {needs}." if blocked else "."))
    if options and result.minor and result.minor <= UNSUPPORTED:
        notes.append(f"Python 3.{result.minor} no longer gets security fixes, so don't use this with files or sites you don't trust.")
    if result.uvx_fails:
        notes.append("it crashes when run with uvx, but works once installed.")
    install = ["uv", "tool", "install", *options, args.tool]
    if repaired:
        print(f"\n  {_quote(install)}\n")
    for note in notes:
        print(_plain(f"Note: {note}"))
    if not repaired:
        return 0
    print("Only --help was checked, so parts of it may still fail.", flush=True)
    try:
        if not args.yes:
            if not sys.stdin.isatty():
                return 0
            if input(f"Install it now, so `{result.command}` works? [y/N] ").strip().lower() not in ("y", "yes"):
                thanks.ask_once()
                return 0
        code = subprocess.run([_program("uv"), *install[1:]], env=checkup._child_env()).returncode
        if code == 0:
            thanks.ask_once()
        return code
    except EOFError:
        print()
        return 0
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130
