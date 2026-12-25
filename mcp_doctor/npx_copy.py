"""npx keeps a copy of every package it runs. When that copy is damaged, or was built for another
version of Node, the server crashes on every start. A fresh copy fixes it.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from mcp_doctor import checkup

DOWNLOAD_TIMEOUT = 120.0  # a fresh copy has to be downloaded first


def named_in(text: str) -> str | None:
    """The id of the npx copy an error message comes from. Only the id: the rest of the path is the server's word."""
    m = re.search(r"[\\/]_npx[\\/]([0-9a-f]{16})[\\/]", text)
    return m[1] if m else None


def folder(copy: str, server: checkup.Server) -> Path | None:
    """Where npm keeps this copy, or None when it isn't one npx made."""
    env = {**checkup._child_env(), **server.env}
    npm = shutil.which("npm", path=env.get("PATH"))
    if npm is None:
        return None
    try:
        done = subprocess.run([npm, "config", "get", "cache"], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=30, env=env, cwd=server.cwd, stdin=subprocess.DEVNULL)
        found = Path(done.stdout.strip()) / "_npx" / copy
        made_by_npx = "_npx" in json.loads((found / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return None
    return found if done.returncode == 0 and found.is_absolute() and made_by_npx and not found.is_symlink() else None


def try_fresh(server: checkup.Server, timeout: float) -> checkup.Result:
    """Start the server from a new copy in a temporary cache. The user's own cache isn't touched."""
    with tempfile.TemporaryDirectory(prefix="mcp-doctor-npx-", ignore_cleanup_errors=True) as cache:
        names = {"npm_config_cache", *(k for k in (*os.environ, *server.env) if k.lower() == "npm_config_cache")}
        fresh = dataclasses.replace(server, env={**server.env, **dict.fromkeys(names, cache)})
        return checkup.check(fresh, max(timeout, DOWNLOAD_TIMEOUT))


def set_aside(copy: Path) -> Path:
    """Rename the copy, so npx makes a new one. Nothing is deleted."""
    kept = copy.with_name(f"{copy.name}.old-{time.strftime('%Y%m%d-%H%M%S')}")
    copy.rename(kept)
    return kept
