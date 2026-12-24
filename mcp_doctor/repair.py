"""`checkup --fix`: try a repair on a copy, and change the config only if the server then starts.

The only change it makes is to add options in front of a server's `args`. The rest of the
file keeps its comments, order and spacing: the new text goes in at one spot, and the file is
written only if reading it back gives exactly the old settings plus those options.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from mcp_doctor import checkup, history

MAX_STEPS = 3  # one repair can uncover the next, like a newer Python and then an older mcp


def prove(result, timeout: float):
    """(options to add or None, the last result). Starts the server with each repair to find out."""
    server, added = result.server, []
    now = result
    for _ in range(MAX_STEPS):
        if not now.repair or any(option in added for option in now.repair[::2]):
            break
        added = [*now.repair, *added]
        now = checkup.check(dataclasses.replace(server, args=[*added, *server.args]), timeout)
        if now.tools is not None and not now.repair:
            return (added if now.tools >= (result.tools or 0) else None), now
    return None, now


def _entries(app: str, data: dict, cwd: str | None):
    """Every server entry in a config, as (path to it, name, app label, folder, raw entry)."""
    for table in ("mcpServers", "servers", "mcp_servers"):
        if isinstance(data.get(table), dict):
            for name, raw in data[table].items():
                yield (table, name), name, app, cwd, raw
    if app == "Claude Code" and isinstance(data.get("projects"), dict):
        for folder, project in data["projects"].items():
            entries = project.get("mcpServers") if isinstance(project, dict) else None
            for name, raw in (entries.items() if isinstance(entries, dict) else ()):
                yield ("projects", folder, "mcpServers", name), name, app, folder, raw


def places(server, sources) -> list[tuple[str, Path, tuple]]:
    """Where this exact server is set up: (app, file, path to its entry)."""
    found = []
    for app, path, cwd in sources:
        try:
            data = checkup._load(path) if path.is_file() else {}
        except (OSError, ValueError):
            continue
        for keys, name, label, folder, raw in _entries(app, data, cwd):
            if name == server.name and checkup._parse_server(name, label, raw, folder).key() == server.key():
                found.append((app, path, keys))
    return found


_SPACE = re.compile(r"(?:\s|//[^\n]*|/\*.*?\*/)*", re.S)
_STRING = re.compile(r'"(?:\\.|[^"\\])*"')
_SCALAR = re.compile(r"[^\s,\]}/]+")


def _json_array(text: str, wanted: tuple) -> int | None:
    """The position just after the `[` of the array at this path, in JSON with or without comments."""
    found = None

    def value(at: int, path: tuple) -> int:
        nonlocal found
        at = _SPACE.match(text, at).end()
        if text[at] in "{[":
            closing = "}" if text[at] == "{" else "]"
            if text[at] == "[" and path == wanted:
                found = at + 1
            at, index = _SPACE.match(text, at + 1).end(), 0
            while text[at] != closing:
                key: object = index
                if closing == "}":
                    m = _STRING.match(text, at)
                    key = json.loads(m[0])
                    at = _SPACE.match(text, m.end()).end() + 1  # the colon
                at = _SPACE.match(text, value(at, (*path, key))).end()
                index += 1
                if text[at] == ",":
                    at = _SPACE.match(text, at + 1).end()
            return at + 1
        return (_STRING.match(text, at) or _SCALAR.match(text, at)).end()

    try:
        value(1 if text.startswith("\ufeff") else 0, ())
    except (AttributeError, IndexError, ValueError, RecursionError):
        return None
    return found


def _toml_array(text: str, wanted: tuple) -> int | None:
    table, name, key = wanted
    names = "|".join(re.escape(n) for n in (name, json.dumps(name), f"'{name}'"))
    m = re.search(rf"^[ \t]*\[[ \t]*{table}[ \t]*\.[ \t]*(?:{names})[ \t]*\][^\n]*\n(?P<body>(?:(?![ \t]*\[).*(?:\n|\Z))*)", text, re.M)
    args = re.search(rf"^[ \t]*{key}[ \t]*=[ \t]*\[", m["body"], re.M) if m else None
    return m.start("body") + args.end() if args else None


def add_options(path: Path, keys: tuple, options: list[str]) -> bytes | None:
    """The file with these options in front of the entry's `args`, or None when that can't be done exactly."""
    text = path.read_bytes().decode("utf-8")
    at = (_toml_array if path.suffix == ".toml" else _json_array)(text, (*keys, "args"))
    if at is None:
        return None
    space = re.match(r"\s*", text[at:])[0]
    if text[at + len(space):at + len(space) + 1] == "]":
        return None
    if "\n" in space:  # one item per line
        new = "".join(f"{space}{json.dumps(o)}," for o in options)
    else:
        new = space + "".join(f"{json.dumps(o)}, " for o in options).rstrip(" ") + ("" if space else " ")
    changed = (text[:at] + new + text[at:]).encode("utf-8")

    expected = copy.deepcopy(checkup._load(path))
    entry = expected
    for key in keys:
        entry = entry[key]
    entry["args"] = [*options, *entry["args"]]
    with tempfile.TemporaryDirectory() as folder:
        trial = Path(folder) / path.name
        trial.write_bytes(changed)
        try:
            return changed if checkup._load(trial) == expected else None
        except ValueError:
            return None


def write(path: Path, before: bytes, after: bytes) -> Path:
    """Replace the file, unless it changed in the meantime. Returns where the old one was kept."""
    target = path.resolve()  # a config can be a link into someone's dotfiles
    kept = history.file().parent / "backups"
    kept.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle, backup = tempfile.mkstemp(dir=kept, prefix=time.strftime("%Y%m%d-%H%M%S-"), suffix=f"-{path.name}")
    with os.fdopen(handle, "wb") as f:  # readable only by the user: configs hold keys
        f.write(before)
    handle, temporary = tempfile.mkstemp(dir=target.parent, prefix=".mcp-doctor-")
    try:
        with os.fdopen(handle, "wb") as f:
            f.write(after)
        shutil.copymode(target, temporary)
        if target.read_bytes() != before:
            raise OSError("it changed while this was running, so it was left alone")
        os.replace(temporary, target)
    except OSError:
        os.unlink(temporary)
        os.unlink(backup)
        raise
    return Path(backup)


def run(results: list, sources: list, timeout: float, yes: bool, ask=input, say=print) -> list:
    """Offer the repairs that work, and make them if the user agrees. Returns the results as they are now."""
    todo = [r for r in results if r.repair]
    if not todo:
        say("\nNothing here that --fix can repair." if any(r.status == checkup.BROKEN for r in results) else "\nNothing to repair.")
        return results
    say(f"\nTrying repairs for {checkup._count(len(todo), 'server')}. Your settings aren't changed yet.")
    plan = []
    for r in todo:
        name = checkup.clean(r.server.name, r.server)
        where = places(r.server, sources)
        if not where:
            say(f"  {name}: it comes with a plugin or extension, so its settings aren't yours to change")
            continue
        options, after = prove(r, timeout)
        if not options:
            left = after.problems[0][0] if after.problems and after.problems[0] not in r.problems else ""
            say(f"  {name}: the repair didn't get it working, so it's left alone" + (f". What's still wrong: {left}" if left else ""))
            continue
        say(f"  {name}: works with {' '.join(options)} ({checkup._count(after.tools, 'tool')})")
        plan.append((r, options, after, where))
    if not plan:
        return results
    say("\nTo add in front of `args`:")
    for r, options, _, where in plan:
        for app, path, _ in where:
            say(f"  {checkup.clean(r.server.name, r.server)} in {app}: {json.dumps(options)[1:-1]}  ({path})")
    if not yes:
        try:
            yes = ask("\nMake these changes? [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            say("\nNothing was changed. Add --yes to make these changes without being asked.")
            return results
    if not yes:
        say("Nothing was changed.")
        return results
    fixed, backups = {}, {}
    for r, options, after, where in plan:
        done = 0
        for app, path, keys in where:
            try:
                before = path.read_bytes()
                changed = add_options(path, keys, options)
                if changed is None:
                    say(f"  {app}: couldn't edit {path} safely, so it's unchanged. Add the options by hand.")
                    continue
                backups.setdefault(path, write(path, before, changed))
                done += 1
            except (OSError, ValueError) as e:
                say(f"  {app}: {path} is unchanged: {e}")
        if done == len(where):
            fixed[id(r)] = dataclasses.replace(after, server=r.server)
    if backups:
        say(f"\nRepaired {checkup._count(len(fixed), 'server')}. Restart the app to use {'it' if len(fixed) == 1 else 'them'}.")
        for path, backup in backups.items():
            say(f"  The old {path.name} is kept at {backup}")
    return [fixed.get(id(r), r) for r in results]
