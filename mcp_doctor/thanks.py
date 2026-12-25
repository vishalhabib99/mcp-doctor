"""One request for a GitHub star, after mcp-doctor has fixed something. Shown once per computer, ever.

Only a person at a terminal sees it: never a script, an agent or a CI job. When the note that it was
shown can't be saved, it isn't shown, so it can't come back on every run.
"""

from __future__ import annotations

import os
import sys

from mcp_doctor import history

LINE = "If this helped, please star mcp-doctor so others can find it: https://github.com/vishalhabib99/mcp-doctor"


def ask_once(say=print) -> None:
    if "CI" in os.environ or not (sys.stdin and sys.stdin.isatty() and sys.stdout and sys.stdout.isatty()):
        return
    try:
        shown = history.file().parent / "star-asked"
        shown.parent.mkdir(parents=True, exist_ok=True)
        shown.touch(exist_ok=False)
    except (OSError, RuntimeError):  # shown before, or it can't be saved (RuntimeError: no home folder)
        return
    say(f"\n{LINE}")
