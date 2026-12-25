# Contributing to mcp-doctor

Thanks for helping. Bug reports, wrong findings, docs fixes and code are all welcome, and you don't need to know MCP to start.

## Pick something

- [Good first issues](https://github.com/vishalhabib99/mcp-doctor/labels/good%20first%20issue): small, with the file to change and a way to check it.
- [Help wanted](https://github.com/vishalhabib99/mcp-doctor/labels/help%20wanted): larger, or needing a design choice. Say what you plan in the issue first.
- Your own idea: for anything bigger than a small fix, open an issue before you write the code.

Leave a comment on the issue so two people don't do the same work, then start. You don't need to wait to be assigned.

## Set up

You need Python 3.10 or newer and git.

```bash
git clone https://github.com/YOUR-USERNAME/mcp-doctor.git   # your fork
cd mcp-doctor
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest -n auto                 # about a minute
```

While you work, run only the tests for the part you're changing, for example `pytest tests/test_security_analyzer.py`.

To see the tool's own output:

```bash
mcp-doctor examples/bad_server     # a server with problems on purpose
mcp-doctor checkup --list          # the MCP servers in your apps; starts nothing
```

## Where things are

| To change | Look in | Tests |
|---|---|---|
| `checkup`: finding, starting and explaining installed servers | `mcp_doctor/checkup.py` | `tests/test_checkup.py` |
| `checkup --fix` | `mcp_doctor/repair.py` | `tests/test_repair.py` |
| `slim` | `mcp_doctor/slim.py` | `tests/test_slim.py` |
| Security checks | `mcp_doctor/security.py` | `tests/test_security_analyzer.py` |
| Reading Python servers | `mcp_doctor/analyzer.py` | `tests/test_analyzer.py` |
| Reading TypeScript and JavaScript servers | `mcp_doctor/ts_analyzer.py` | `tests/test_ts_analyzer.py` |
| Reading Go servers | `mcp_doctor/go_analyzer.py` | `tests/test_go_analyzer.py` |
| Reading Rust servers | `mcp_doctor/rs_analyzer.py` | `tests/test_rs_analyzer.py` |
| `--fix` | `mcp_doctor/fix.py` | `tests/test_fix.py` |
| `--sarif` | `mcp_doctor/sarif.py` | `tests/test_sarif.py` |
| `--diff-against` | `mcp_doctor/schema_diff.py` | `tests/test_schema_diff.py` |
| `fuzz` | `mcp_doctor/fuzz/` | `tests/fuzz/` |
| `guard` | `mcp_doctor/guard.py`, `mcp_doctor/guard_hook.py` | `tests/test_guard.py`, `tests/test_guard_hook.py` |

## What makes a change easy to merge

- **One thing per pull request.**
- **A test that fails without your change.** Most tests write a tiny server to a temporary folder and check what mcp-doctor says, so the nearest existing test is usually a good one to copy.
- **No new false alarms.** A wrong finding costs a user more than a missed one. If you add or widen a check, also test similar code that must *not* be flagged.
- **When the code can't tell, say nothing.** mcp-doctor skips what it can't read instead of guessing.
- **No new dependencies** unless the issue says so.
- **Leave the version number alone.** It changes at release.

Run `pytest -n auto` before you open the pull request. If it's your first one here, CI may wait for a maintainer to start it. A draft is fine if you want early feedback.

## Reporting a wrong finding

A false alarm, or a problem mcp-doctor missed, is one of the most useful reports. [Use this form](https://github.com/vishalhabib99/mcp-doctor/issues/new?template=wrong-finding.yml) and include the few lines of server code that show it.

Found a security problem in mcp-doctor itself? Please [report it privately](SECURITY.md).

If mcp-doctor helped you, a star helps other people find it. You don't need to star it to contribute.

Contributions are released under the project's [MIT license](LICENSE). Everyone taking part is expected to follow the [code of conduct](CODE_OF_CONDUCT.md).
