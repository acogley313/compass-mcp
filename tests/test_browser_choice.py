"""Tests for COMPASS_BROWSER / COMPASS_BROWSER_TRN. No browser is started."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import compass_client as cc  # noqa: E402
import web_signin as w  # noqa: E402

URL = "http://localhost:8765/"
RAW = {"ti": "T", "ci": "c", "cs": "s", "iu": "https://i.example", "pu": "https://p.example",
       "oa": "a", "ot": "t", "ru": "http://localhost:18765/cb"}


@pytest.fixture
def mac(monkeypatch):
    """Pretend to be macOS; returns the commands run. Set mac.code to fail them."""
    ran = SimpleNamespace(commands=[], code=0)

    def run(command, **kwargs):
        ran.commands.append(command)
        assert kwargs["stdout"] == subprocess.DEVNULL  # stdout carries the MCP protocol
        return SimpleNamespace(returncode=ran.code)
    monkeypatch.setattr(w.sys, "platform", "darwin")
    monkeypatch.setattr(w.subprocess, "run", run)
    return ran


@pytest.mark.parametrize("choice, command", [
    ("brave", ["open", "-a", "Brave Browser", URL]),
    ("Ecosia Browser", ["open", "-a", "Ecosia Browser", URL]),
    ("Google Chrome incognito", ["open", "-na", "Google Chrome", "--args", "--incognito", URL]),
    ("ecosia private", ["open", "-na", "Ecosia Browser", "--args", "--incognito", URL]),
    ("edge private", ["open", "-na", "Microsoft Edge", "--args", "--inprivate", URL]),
])
def test_mac_commands(mac, choice, command):
    assert w.open_chosen_browser(URL, choice) is None
    assert mac.commands == [command]


@pytest.mark.parametrize("choice, reason", [
    ("netscape", "not a browser"), ("private", "not a browser"),
    ("safari private", "private window"), ("firefox private", "private window"),
])
def test_unusable_choices_run_nothing(mac, choice, reason):
    assert reason in w.open_chosen_browser(URL, choice)
    assert mac.commands == []


def test_missing_browser_is_reported(mac):
    mac.code = 1
    assert "not found" in w.open_chosen_browser(URL, "brave")


def test_windows_uses_the_installed_path_then_the_registered_name(monkeypatch):
    started = []

    def startfile(path, operation, arguments):
        started.append((path, arguments))
        if path == "brave.exe":
            raise FileNotFoundError(path)
    monkeypatch.setattr(w.sys, "platform", "win32")
    monkeypatch.setattr(w.os, "startfile", startfile, raising=False)
    monkeypatch.setenv("ProgramFiles", "PF")
    monkeypatch.setattr(w.os.path, "isfile", lambda p: p.startswith("PF") and "chrome" in p)
    assert w.open_chosen_browser(URL, "chrome private") is None
    assert started[-1][0].endswith("chrome.exe") and started[-1][0].startswith("PF")
    assert started[-1][1] == f"--incognito {URL}"
    assert "not found" in w.open_chosen_browser(URL, "brave")


def test_each_environment_has_its_own_setting(monkeypatch):
    monkeypatch.setenv("COMPASS_BROWSER_TRN", "brave")
    monkeypatch.delenv("COMPASS_BROWSER", raising=False)
    assert cc.IonApiConfig(RAW, base_url_env="COMPASS_BASE_URL_TRN").browser == "brave"
    assert cc.IonApiConfig(RAW).browser == ""


def test_falls_back_to_the_default_browser_and_says_so(monkeypatch, capsys):
    monkeypatch.setenv("COMPASS_BROWSER", "netscape")
    opened = []
    monkeypatch.setattr(w, "open_browser", lambda url: opened.append(url) or True)
    tm = cc.BrowserTokenManager(cc.IonApiConfig(RAW))
    tm.sign_in_wait = 0
    with pytest.raises(cc.SignInRequired, match="COMPASS_BROWSER: 'netscape' is not"):
        tm.get_token(None)
    assert len(opened) == 1
    out = capsys.readouterr()
    assert out.out == "" and "netscape" in out.err
    tm._attempt._finish("test over")
