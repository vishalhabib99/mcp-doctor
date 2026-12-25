import sys

import pytest

from mcp_doctor import history, thanks


@pytest.fixture
def terminal(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "file", lambda: tmp_path / "state" / "checkup.json")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(sys, "stdin", type("In", (), {"isatty": lambda self: True})())
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    return tmp_path


def asked():
    said = []
    thanks.ask_once(said.append)
    return len(said)


def test_it_asks_once_ever(terminal):
    assert [asked(), asked(), asked()] == [1, 0, 0]


def test_it_never_asks_in_ci(terminal, monkeypatch):
    monkeypatch.setenv("CI", "true")
    assert asked() == 0


@pytest.mark.parametrize("stream", ["stdin", "stdout"])
def test_it_never_asks_a_script_or_an_agent(terminal, monkeypatch, stream):
    monkeypatch.setattr(getattr(sys, stream), "isatty", lambda: False, raising=False)
    if stream == "stdin":
        monkeypatch.setattr(sys, "stdin", None)
    assert asked() == 0


def test_it_stays_quiet_when_it_cant_remember(terminal):
    (terminal / "state").write_text("a file where the folder should be")
    assert asked() == 0


def test_no_home_folder_never_spoils_a_repair(terminal, monkeypatch):
    def no_home():
        raise RuntimeError("Could not determine home directory.")
    monkeypatch.setattr(history, "file", no_home)
    assert asked() == 0
