import json
import re
from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_the_manifest_and_commands_are_what_gemini_cli_loads():
    manifest = json.loads((ROOT / "gemini-extension.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "mcp-doctor" and re.fullmatch(r"\d+\.\d+\.\d+", manifest["version"])
    commands = {p.stem: p.read_text(encoding="utf-8") for p in (ROOT / "commands").glob("*.toml")}
    assert set(commands) == {"mcp-checkup", "mcp-lint"}
    for text in commands.values():
        assert "uvx mcp-server-lint@latest" in text
        assert "!{" not in text  # that syntax would run a shell command before the model reads anything
    assert "{{args}}" in commands["mcp-lint"]
