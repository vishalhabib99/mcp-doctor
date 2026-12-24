"""What `checkup` saw last time, so it can say when a server quietly lost tools.

One small JSON file on this machine: each working server's name, the app it's set up
in, its tool names, the version it reports, and the date. No commands, arguments,
settings, headers or addresses. A project's folder is kept only as a short hash.
A missing, damaged or unwritable file never stops a checkup.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import tempfile
from collections import Counter
from pathlib import Path

MAX_TOOLS = 5000


def file() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / "mcp-doctor" / "checkup.json"


def load() -> dict:
    try:
        saved = json.loads(file().read_text(encoding="utf-8"))["servers"]
        return saved if isinstance(saved, dict) else {}
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return {}


def save(servers: dict) -> bool:
    target, temporary = file(), None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=target.parent, prefix=".checkup-")  # readable only by the user
        with os.fdopen(handle, "w", encoding="utf-8") as f:
            json.dump({"servers": servers}, f)
        os.replace(temporary, target)
        return True
    except (OSError, ValueError):
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        return False


def _numbers(version) -> tuple[int, ...] | None:
    if not isinstance(version, str) or not re.fullmatch(r"v?\d{1,9}(\.\d{1,9}){0,5}", version):
        return None
    parts = [int(n) for n in version.lstrip("v").split(".")]
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def usable(before) -> bool:
    return isinstance(before, dict) and isinstance(before.get("tools"), list)


def compare(before, now: dict) -> str | None:
    """What got worse since last time, or None. New tools and newer versions are fine."""
    if not usable(before):
        return None
    current = set(now["tools"])
    lost = [t for t in before["tools"] if isinstance(t, str) and t not in current]
    old, new = _numbers(before.get("version")), _numbers(now["version"])
    older = old is not None and new is not None and new < old
    if not lost and not older:
        return None
    said = []
    if lost:
        names = ", ".join(lost[:3]) + (f" and {len(lost) - 3:,} more" if len(lost) > 3 else "")
        said.append(f"{len(lost):,} {'tool it had is' if len(lost) == 1 else 'tools it had are'} gone ({names}): "
                    f"it had {len(before['tools']):,}, now {len(now['tools']):,}")
    if older:
        said.append(f"it went from version {before['version']} back to {now['version']}")
    elif before.get("version") != now["version"] and before.get("version") and now["version"]:
        said.append(f"its version went from {before['version']} to {now['version']}")
    date = before.get("date")
    when = f" ({date})" if isinstance(date, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", date) else ""
    return f"since the last checkup{when}, " + ", and ".join(said)


def update(seen: list[tuple[str, dict]]) -> dict[int, str]:
    """Compare what was just seen with last time, then remember it. Returns what got worse,
    by position in `seen`. Two servers under one key can't be told apart, so they're left out,
    and so is a server with more tools than are worth saving."""
    saved = load()
    times = Counter(key for key, _ in seen)
    today = datetime.date.today().isoformat()
    worse = {}
    for i, (key, now) in enumerate(seen):
        if times[key] > 1:
            continue
        if len(now["tools"]) > MAX_TOOLS:  # a list cut short would look like lost tools next time
            saved.pop(key, None)
            continue
        change = compare(saved.get(key), now)
        if change:
            worse[i] = change
        saved[key] = {**now, "date": today}
    if seen:
        save(saved)
    return worse
