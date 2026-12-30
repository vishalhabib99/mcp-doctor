"""`checkup --fix`: try a repair on a copy, and change the config only if the server then starts.

The only change it makes to a config is to add options in front of a server's `args`. (A damaged
npx copy is set aside instead, see npx_copy.py.) The rest of the file keeps its comments, order and spacing: the new text goes in at one spot, and the file is
written only if reading it back gives exactly the old settings plus those options.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from mcp_doctor import checkup, history, npx_copy, thanks

MAX_STEPS = 3  # one repair can uncover the next, like a newer Python and then an older mcp


def prove(result, timeout: float):
    """(options to add or None, the last result). Starts the server with each repair to find out."""
    server, added = result.server, []
    now, best = result, None
    for _ in range(MAX_STEPS):
        # --with can be needed for two packages; the same repair twice, or two Pythons, can't help.
        if not now.repair or now.repair[1] in added or (now.repair[0] == "--python" and "--python" in added):
            break
        added = [*now.repair, *added]
        now = checkup.check(dataclasses.replace(server, args=[*added, *server.args]), timeout)
        # Running isn't enough when it already ran: the repair has to have changed something.
        if now.tools is not None and now.tools >= (result.tools or 0) and (result.tools is None or now.repair != result.repair):
            best = added, now
    return best or (None, now)


def _entries(app: str, data: dict, cwd: str | None):
    """Every server entry in a config, as (path to it, name, app label, folder, raw entry)."""
    for table in ("mcpServers", "servers", "mcp_servers", "context_servers"):
        if isinstance(data.get(table), dict):
            for name, raw in data[table].items():
                nested = app == "Cline" and isinstance(raw, dict) and isinstance(raw.get("transport"), dict)
                yield (table, name, *(["transport"] if nested else [])), name, app, cwd, raw
    if app == "Claude Code" and isinstance(data.get("projects"), dict):
        for folder, project in data["projects"].items():
            entries = project.get("mcpServers") if isinstance(project, dict) else None
            for name, raw in (entries.items() if isinstance(entries, dict) else ()):
                yield ("projects", folder, "mcpServers", name), name, f"Claude Code in {Path(folder).name or folder}", folder, raw


@dataclasses.dataclass
class Place:
    """One entry in one file. Two apps can share the file, through a link."""
    apps: list[str]
    path: Path
    keys: tuple
    cwd: str | None

    def __str__(self):
        shown = [f"Claude Code for {self.keys[1]}"] if self.keys[0] == "projects" else self.apps
        return " and ".join(shown)


def places(server, sources) -> list[Place]:
    """Where this exact server is set up in files the user edits."""
    found: dict = {}
    for app, path, cwd in sources:
        try:
            data = checkup._load(path) if path.is_file() else {}
        except (OSError, ValueError, RecursionError):
            continue
        for keys, name, label, folder, raw in _entries(app, data, cwd):
            if name == server.name and checkup._parse_server(name, label, raw, folder).key() == server.key():
                place = found.setdefault((path.resolve(), keys), Place([], path, keys, folder))
                if label not in place.apps:
                    place.apps.append(label)
    return list(found.values())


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
    except (AttributeError, IndexError, TypeError, ValueError, RecursionError):
        return None
    return found


def _toml_array(text: str, wanted: tuple) -> int | None:
    table, name, key = wanted
    names = "|".join(re.escape(n) for n in (name, json.dumps(name), f"'{name}'"))
    m = re.search(rf"^[ \t]*\[[ \t]*{table}[ \t]*\.[ \t]*(?:{names})[ \t]*\][^\n]*\n(?P<body>(?:(?![ \t]*\[).*(?:\n|\Z))*)", text, re.M)
    args = re.search(rf"^[ \t]*{key}[ \t]*=[ \t]*\[", m["body"], re.M) if m else None
    return m.start("body") + args.end() if args else None


def add_options(before: bytes, suffix: str, keys: tuple, options: list[str]) -> bytes | None:
    """The file with these options in front of the entry's `args`, or None when that can't be done exactly."""
    text = before.decode("utf-8")
    at = (_toml_array if suffix == ".toml" else _json_array)(text, (*keys, "args"))
    if at is None:
        return None
    space = re.match(r"\s*", text[at:])[0]
    if text[at + len(space):at + len(space) + 1] == "]":
        return None
    if "\n" in space:  # one item per line
        new = "".join(f"{space}{json.dumps(o)}," for o in options)
    else:
        new = space + "".join(f"{json.dumps(o)}, " for o in options).rstrip(" ") + ("" if space else " ")
    changed = text[:at] + new + text[at:]
    try:
        expected = _parse(before, suffix)
        _entry(expected, keys)["args"][:0] = options
        return changed.encode("utf-8") if checkup._parse_config(changed.removeprefix("\ufeff"), suffix) == expected else None
    except ValueError:
        return None


def _parse(content: bytes, suffix: str) -> dict:
    return checkup._parse_config(content.decode("utf-8-sig"), suffix)


def _entry(data: dict, keys: tuple) -> dict:
    for key in keys:
        data = data[key]
    return data


def edit(place: Place, server, options: list[str]) -> Path:
    """Add the options at this place. Returns where the old file was kept, or raises and changes nothing."""
    try:
        before = place.path.read_bytes()
        # It can have changed since it was tested. Other parts of the file may, and often do.
        raw = _entry(_parse(before, place.path.suffix), place.keys)
        if checkup._parse_server(server.name, "", raw, place.cwd).key() != server.key():
            raise OSError("this server's settings changed while --fix was running")
        after = add_options(before, place.path.suffix, place.keys, options)
    except (KeyError, IndexError, TypeError, ValueError, RecursionError):
        after = None
    if after is None:
        raise OSError("it can't be edited safely. Add the options by hand")
    return write(place.path, before, after)


def _discard(name: str) -> None:
    try:
        os.chmod(name, 0o600)  # Windows won't delete a read-only file
        os.unlink(name)
    except OSError:
        pass


def write(path: Path, before: bytes, after: bytes) -> Path:
    """Replace the file, unless it changed in the meantime. Returns where the old one was kept."""
    target = path.resolve()  # a config can be a link into someone's dotfiles
    if not os.access(target, os.W_OK):
        raise OSError("it's read-only")
    kept = history.file().parent / "backups"
    kept.mkdir(parents=True, exist_ok=True, mode=0o700)
    made = []
    try:
        handle, backup = tempfile.mkstemp(dir=kept, prefix=time.strftime("%Y%m%d-%H%M%S-"), suffix=f"-{path.name}")
        made.append(backup)
        with os.fdopen(handle, "wb") as f:  # readable only by the user: configs hold keys
            f.write(before)
        handle, temporary = tempfile.mkstemp(dir=target.parent, prefix=".mcp-doctor-")
        made.append(temporary)
        with os.fdopen(handle, "wb") as f:
            f.write(after)
        shutil.copymode(target, temporary)
        if target.read_bytes() != before:
            raise OSError("it changed while --fix was running")
        os.replace(temporary, target)
    except BaseException:
        # If the file was already replaced, the backup is the only copy of the old one.
        if len(made) < 2 or os.path.exists(made[1]):
            for name in made:
                _discard(name)
        raise
    return Path(backup)


def run(results: list, sources: list, timeout: float, yes: bool, ask=input, say=print) -> list:
    """Offer the repairs that work, and make them if the user agrees. Returns the results as they are now."""
    todo = [r for r in results if r.repair or r.npx_copy]
    if not todo:
        say("\nNothing here that --fix can repair." if any(r.status == checkup.BROKEN for r in results) else "\nNothing to repair.")
        return results
    say(f"\nTrying repairs for {checkup._count(len(todo), 'server')}. Your settings aren't changed yet.")
    plan, copies = [], {}
    for r in todo:
        name = checkup.clean(r.server.name, r.server)
        if r.npx_copy:
            _plan_copy(r, name, copies, timeout, say)
            continue
        where = places(r.server, sources)
        if not where:
            say(f"  {name}: it comes from {' and '.join(r.server.apps)}, which --fix can't edit")
            continue
        options, after = prove(r, timeout)
        if not options:
            left = after.problems[0][0] if after.problems and after.problems[0] not in r.problems else ""
            say(f"  {name}: the repair didn't get it working, so it's left alone" + (f". What's still wrong: {left}" if left else ""))
            continue
        say(f"  {name}: works with {' '.join(options)} ({checkup._count(after.tools, 'tool')})")
        plan.append((r, options, after, where))
    if not plan and not copies:
        return results
    if copies:
        say("\nTo set aside, so npx downloads a fresh copy:")
        for copy, users in copies.items():
            say(f"  {', '.join(checkup.clean(r.server.name, r.server) for r, _ in users)}: {copy}")
    if plan:
        say("\nTo add in front of `args`:")
    for r, options, _, where in plan:
        name = checkup.clean(r.server.name, r.server)
        for place in where:
            say(f"  {name} in {place}: {json.dumps(options)[1:-1]}  ({place.path})")
        for app in _out_of_reach(r.server, where):
            say(f"  {name} also comes from {app}, which --fix can't edit, so that copy stays broken")
    if not yes:
        try:
            yes = ask("\nMake these changes? [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            say("\nNothing was changed. Add --yes to make these changes without being asked.")
            return results
    if not yes:
        say("Nothing was changed.")
        return results
    fixed, partly, backups, kept = {}, [], {}, []
    try:
        for copy, users in copies.items():
            try:
                kept.append(npx_copy.set_aside(copy))
            except OSError as e:
                say(f"  {copy} is unchanged: {e.strerror or e}. Close the apps that use it and try again")
                continue
            for r, after in users:
                fixed[id(r)] = dataclasses.replace(after, server=r.server)
        for r, options, after, where in plan:
            name, done = checkup.clean(r.server.name, r.server), []
            for place in where:
                try:
                    backup = edit(place, r.server, options)
                    backups.setdefault(place.path.resolve(), (place.path, backup))
                    done.append(str(place))
                except OSError as e:
                    say(f"  {name} in {place} is unchanged: {e.strerror or e}  ({place.path})")
            if len(done) == len(where) and not _out_of_reach(r.server, where):
                fixed[id(r)] = dataclasses.replace(after, server=r.server)
            elif done:
                partly.append(f"{name}: repaired in {' and '.join(done)} only")
    finally:  # when it's stopped halfway too, say what was changed
        if fixed:
            say(f"\nRepaired {checkup._count(len(fixed), 'server')}. Restart the app to use {'it' if len(fixed) == 1 else 'them'}.")
        for line in partly:
            say(f"  {line}")
        for path, backup in backups.values():
            say(f"  The old {path.name} is kept at {backup}")
        for old in kept:
            say(f"  The old copy is at {old}. You can delete it once the server works. The next start takes longer, while npx downloads")
    if fixed:
        thanks.ask_once(say)
    return [fixed.get(id(r), r) for r in results]


def _plan_copy(r, name: str, copies: dict, timeout: float, say) -> None:
    """Try the server from a fresh npx copy, and note the old one if that works."""
    copy = npx_copy.folder(r.npx_copy, r.server)
    if copy is None:
        say(f"  {name}: npx's saved copy of it wasn't found, so it's left alone")
        return
    after = npx_copy.try_fresh(r.server, timeout)
    if after.tools is not None:
        say(f"  {name}: works from a fresh copy ({checkup._count(after.tools, 'tool')})")
        copies.setdefault(copy, []).append((r, after))
    elif after.npx_copy:
        say(f"  {name}: a fresh copy has the same problem, so the package itself is broken. Tell its maintainer, or use an older version")
    else:
        say(f"  {name}: a fresh copy didn't get it working, so it's left alone. What's still wrong: {after.problems[0][0]}")


def _out_of_reach(server, where: list[Place]) -> list[str]:
    """Apps, plugins and extensions that have this server somewhere --fix can't edit."""
    return [app for app in server.apps if not any(app in place.apps for place in where)]
