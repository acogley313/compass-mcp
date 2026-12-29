"""Tests for COMPASS_BROWSER / COMPASS_BROWSER_TRN. No real browser is started."""
from __future__ import annotations

import ntpath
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


@pytest.fixture
def windows(monkeypatch):
    """Pretend to be Windows. Fill in .files and .registry; .started has the launches."""
    pc = SimpleNamespace(files=set(), registry={}, started=[])

    def query_value(root, key):
        try:
            return pc.registry[root, key.rsplit("\\", 1)[-1]]
        except KeyError:
            raise FileNotFoundError(key) from None
    monkeypatch.setitem(sys.modules, "winreg", SimpleNamespace(
        HKEY_CURRENT_USER="user", HKEY_LOCAL_MACHINE="machine", QueryValue=query_value))
    monkeypatch.setattr(w.sys, "platform", "win32")
    monkeypatch.setattr(w.os, "path", ntpath)
    monkeypatch.setattr(ntpath, "isfile", lambda p: p in pc.files)
    monkeypatch.setattr(w.os, "startfile", lambda path, operation, arguments:
                        pc.started.append((path, arguments)), raising=False)
    for v in ("LOCALAPPDATA", "ProgramFiles(x86)"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("ProgramFiles", r"C:\Program Files")
    return pc


def test_windows_uses_the_usual_folder(windows):
    path = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
    windows.files.add(path)
    assert w.open_chosen_browser(URL, "chrome private") is None
    assert windows.started == [(path, f"--incognito {URL}")]


@pytest.mark.parametrize("root", ["user", "machine"])
def test_windows_uses_the_registered_path(windows, root):
    windows.files.add(r"D:\Apps\brave.exe")
    windows.registry[root, "brave.exe"] = r'"D:\Apps\brave.exe"'
    assert w.open_chosen_browser(URL, "brave") is None
    assert windows.started == [(r"D:\Apps\brave.exe", URL)]


def test_windows_never_runs_a_bare_name(windows):
    windows.files.add("brave.exe")  # in the current folder
    assert "not found" in w.open_chosen_browser(URL, "brave")
    windows.registry["user", "brave.exe"] = "brave.exe"
    assert "not found" in w.open_chosen_browser(URL, "brave")
    assert windows.started == []


@pytest.fixture
def linux(monkeypatch, tmp_path):
    """Pretend to be Linux with no browsers; returns a function that adds one."""
    monkeypatch.setattr(w.sys, "platform", "linux")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setattr(w, "LINUX_LAUNCHER_DIRS", (str(tmp_path / "exports"),))
    monkeypatch.setattr(w, "STARTUP_CHECK", 0.5)

    def add(folder, name, script):
        path = tmp_path / folder / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)
    return add


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="runs shell scripts")


@posix_only
@pytest.mark.parametrize("script, problem", [
    ("exit 0", None), ("exec /bin/sleep 1", None), ("exit 1", "exit code 1")])
def test_linux_browser_that_fails_to_start_is_reported(linux, script, problem):
    linux("bin", "firefox", script)
    result = w.open_chosen_browser(URL, "firefox")
    assert result is None if problem is None else problem in result


@posix_only
@pytest.mark.parametrize("folder, name", [
    ("bin", "ecosia"), ("exports", "ecosia"), ("exports", "org.ecosia.Browser")])
def test_linux_finds_ecosia_from_snap_or_flatpak(linux, folder, name):
    assert "not found" in w.open_chosen_browser(URL, "ecosia")
    linux(folder, name, "exit 0")
    assert w.open_chosen_browser(URL, "ecosia") is None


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
