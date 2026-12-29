"""Tests for browser sign-in and for finding .ionapi files.

The Infor side is faked with httpx.MockTransport; the local sign-in page is the
real one, driven over HTTP.
"""
from __future__ import annotations

import base64
import hashlib
import json
import socket
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import compass_client as cc  # noqa: E402
import web_signin  # noqa: E402

BASE = {
    "ti": "T_TRN", "cn": "app", "ci": "T_TRN~client", "cs": "client-secret",
    "iu": "https://ion.example.com", "pu": "https://sso.example.com:443/T_TRN/as/",
    "oa": "authorization.oauth2", "ot": "token.oauth2", "sc": [], "v": "1.1",
}


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    for var in ("IONAPI_FILE", "IONAPI_FILE_TRN", "COMPASS_OAUTH_SCOPE", "COMPASS_OAUTH_SCOPE_TRN",
                "COMPASS_BROWSER", "COMPASS_BROWSER_TRN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(cc.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(cc, "_browser_tokens", {})


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Infor:
    """Fake token endpoint that checks PKCE and issues tok-1, tok-2, ..."""

    def __init__(self, refresh=True):
        self.refresh, self.requests, self.fail = refresh, [], None
        self.challenge = ""
        self.client = httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, request):
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.requests.append(form)
        if self.fail:
            return self.fail
        if form["grant_type"] == "authorization_code":
            digest = hashlib.sha256(form["code_verifier"].encode()).digest()
            assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == self.challenge
        n = len(self.requests)
        body = {"access_token": f"tok-{n}", "expires_in": 7200}
        if self.refresh:
            body["refresh_token"] = f"ref-{n}"
        return httpx.Response(200, json=body)


def user(monkeypatch, infor, act):
    """Stand in for the browser: run *act(local_url, authorize_query)* on open."""
    opened = []

    def open_browser(url):
        opened.append(url)

        def go():
            page = httpx.get(url)
            target = page.headers.get("Location") or page.text.split("href='")[1].split("'")[0]
            q = {k: v[0] for k, v in parse_qs(urlsplit(target.replace("&amp;", "&")).query).items()}
            infor.challenge = q["code_challenge"]
            act(url, q)
        threading.Thread(target=go, daemon=True).start()
        return True
    monkeypatch.setattr(web_signin, "open_browser", open_browser)
    return opened


def approve(url, q):
    r = httpx.get(q["redirect_uri"], params={"code": "abc", "state": q["state"]})
    assert r.status_code == 200 and "signed in" in r.text


def manager(ru=None, **extra):
    ru = ru or f"http://localhost:{free_port()}/callback"
    return cc.BrowserTokenManager(cc.IonApiConfig(
        {**BASE, "ru": ru, **extra}, base_url_env="COMPASS_BASE_URL_TRN"))


# --- which file is used -----------------------------------------------------

def put(folder, *names):
    folder.mkdir(parents=True, exist_ok=True)
    for n in names:
        (folder / n).write_text("{}")


TRN = ("IONAPI_FILE_TRN", "credentials_trn.ionapi")


def test_hyphenated_training_name_is_accepted(tmp_path):
    put(tmp_path / "creds", "credentials-trn.ionapi")
    assert cc.find_ionapi_file(tmp_path, *TRN).name == "credentials-trn.ionapi"
    put(tmp_path / "creds", "credentials_trn.ionapi")
    assert cc.find_ionapi_file(tmp_path, *TRN).name == "credentials_trn.ionapi"


@pytest.mark.parametrize("env, name", [
    ((), "credentials.ionapi"),
    (("IONAPI_FILE_TRN", "credentials_trn.ionapi"), "credentials_trn.ionapi"),
])
def test_creds_folder_is_searched_first(tmp_path, env, name):
    put(tmp_path, name)
    assert cc.find_ionapi_file(tmp_path, *env) == tmp_path / name
    put(tmp_path / "creds", name)
    assert cc.find_ionapi_file(tmp_path, *env) == tmp_path / "creds" / name


def test_creds_folder_with_only_training_does_not_serve_production(tmp_path):
    put(tmp_path / "creds", "credentials_trn.ionapi")
    with pytest.raises(FileNotFoundError, match="creds"):
        cc.find_ionapi_file(tmp_path)


def test_production_catch_all_skips_training_files(tmp_path):
    put(tmp_path, "credentials_trn.ionapi")
    (tmp_path / "a-download.ionapi").write_text(json.dumps({"ti": "T_TRN"}))
    with pytest.raises(FileNotFoundError):
        cc.find_ionapi_file(tmp_path)
    (tmp_path / "my-app.ionapi").write_text(json.dumps({"ti": "T_PRD"}))
    assert cc.find_ionapi_file(tmp_path).name == "my-app.ionapi"


def test_installed_folder_is_searched(tmp_path):
    put(tmp_path / "home" / "compass-mcp", "credentials.ionapi")
    assert cc.find_ionapi_file(tmp_path).parent.name == "compass-mcp"
    put(tmp_path / "home" / "compass-mcp" / "creds", "credentials.ionapi")
    assert cc.find_ionapi_file(tmp_path).parent.name == "creds"


def test_env_var_can_point_to_any_file_name(tmp_path, monkeypatch):
    put(tmp_path, "my-browser-file.ionapi", "credentials_trn.ionapi")
    monkeypatch.setenv("IONAPI_FILE_TRN", str(tmp_path / "my-browser-file.ionapi"))
    assert cc.find_ionapi_file(tmp_path, *TRN).name == "my-browser-file.ionapi"


def test_env_var_can_be_a_bare_name_or_relative_path(tmp_path, monkeypatch):
    app, cwd = tmp_path / "app", tmp_path / "cwd"
    put(app / "creds", "client-trn.ionapi")
    put(app, "client-trn.ionapi", "beside.ionapi")
    put(cwd, "local.ionapi")
    monkeypatch.chdir(cwd)
    for value, expected in [
        ("client-trn.ionapi", app / "creds" / "client-trn.ionapi"),
        ("beside.ionapi", app / "beside.ionapi"),
        ("creds/client-trn.ionapi", app / "creds" / "client-trn.ionapi"),
        ("local.ionapi", cwd / "local.ionapi"),
    ]:
        monkeypatch.setenv("IONAPI_FILE_TRN", value)
        assert cc.find_ionapi_file(app, *TRN).resolve() == expected.resolve()
    monkeypatch.setenv("IONAPI_FILE_TRN", "missing.ionapi")
    with pytest.raises(FileNotFoundError, match="missing file.*creds"):
        cc.find_ionapi_file(app, *TRN)


@pytest.mark.parametrize("tenant, base_url_env, ok", [
    ("T_TRN", "COMPASS_BASE_URL_TRN", True), ("T_PRD", "COMPASS_BASE_URL", True),
    ("T_TRN", "COMPASS_BASE_URL", False), ("T_PRD", "COMPASS_BASE_URL_TRN", False),
])
def test_browser_file_for_the_other_environment_is_refused(tenant, base_url_env, ok):
    raw = {**BASE, "ti": tenant, "ru": "http://localhost:1/cb"}
    if ok:
        assert cc.IonApiConfig(raw, base_url_env=base_url_env).grant_type == "authorization_code"
    else:
        with pytest.raises(ValueError, match="this file is for tenant"):
            cc.IonApiConfig(raw, base_url_env=base_url_env)


# --- signing in -------------------------------------------------------------

def test_localhost_redirect_signs_in(monkeypatch):
    infor, tm = Infor(), manager(sc=["Infor-DataFabric"])
    seen = []
    opened = user(monkeypatch, infor, lambda url, q: (seen.append(q), approve(url, q)))
    assert tm.get_token(infor.client) == "tok-1"
    assert tm.get_token(infor.client) == "tok-1" and len(opened) == 1
    assert seen[0]["client_id"] == "T_TRN~client" and seen[0]["scope"] == "Infor-DataFabric"
    sent = infor.requests[0]
    assert sent["code"] == "abc" and sent["client_secret"] == "client-secret"
    assert sent["redirect_uri"] == tm.cfg.redirect_uri


def test_redirect_to_the_root_path(monkeypatch):
    infor, tm = Infor(), manager(f"http://localhost:{free_port()}")
    user(monkeypatch, infor, approve)
    assert tm.get_token(infor.client) == "tok-1"


def test_other_redirect_is_pasted(monkeypatch):
    infor, tm = Infor(), manager("https://elsewhere.example/")

    def paste(url, q):
        wrong = httpx.post(url, data={"address": "https://elsewhere.example/?code=x&state=y"})
        assert wrong.status_code == 400
        early = httpx.post(url, data={"address": f"https://sso.example.com/a?state={q['state']}"})
        assert early.status_code == 400 and "Finish signing in" in early.text
        ok = httpx.post(url, data={"address": f"https://elsewhere.example/?code=abc&state={q['state']}"})
        assert ok.status_code == 200
    user(monkeypatch, infor, paste)
    assert tm.get_token(infor.client) == "tok-1"


def test_forged_callback_and_foreign_host_are_ignored(monkeypatch):
    infor, tm = Infor(), manager()

    def act(url, q):
        assert httpx.get(q["redirect_uri"], params={"code": "evil", "state": "bad"}).status_code == 400
        assert httpx.get(url, headers={"Host": "evil.example"}).status_code == 403
        assert infor.requests == []
        approve(url, q)
    user(monkeypatch, infor, act)
    assert tm.get_token(infor.client) == "tok-1"


def test_denied_sign_in_can_be_retried(monkeypatch):
    infor, tm = Infor(), manager()
    user(monkeypatch, infor, lambda url, q: httpx.get(
        q["redirect_uri"], params={"error": "access_denied", "state": q["state"]}))
    with pytest.raises(RuntimeError, match="access_denied"):
        tm.get_token(infor.client)
    user(monkeypatch, infor, approve)
    assert tm.get_token(infor.client) == "tok-1"


def test_slow_sign_in_asks_to_retry_and_keeps_the_page(monkeypatch):
    infor, tm = Infor(), manager()
    ready, go = threading.Event(), threading.Event()
    finished = threading.Event()

    def slow(url, q):
        ready.set()
        go.wait(5)
        approve(url, q)
        finished.set()
    opened = user(monkeypatch, infor, slow)
    tm.sign_in_wait = 0.2
    for _ in range(2):
        with pytest.raises(cc.SignInRequired, match="run this request again"):
            tm.get_token(infor.client)
    assert len(opened) == 1  # the second call reused the open page
    go.set()
    assert finished.wait(5)
    assert tm.get_token(infor.client) == "tok-1"

    # That finished attempt must not be mistaken for a new sign-in later on.
    tm._refresh_token = None
    tm.invalidate("tok-1")
    user(monkeypatch, infor, approve)
    tm.sign_in_wait = 5
    assert tm.get_token(infor.client) == "tok-2"


def test_abandoned_attempt_frees_the_port(monkeypatch):
    port = free_port()
    monkeypatch.setattr(web_signin, "open_browser", lambda url: True)

    def attempt(timeout):
        return web_signin.BrowserSignIn("https://x.example/a", "c", f"http://localhost:{port}/cb",
                                        [], lambda c, v: None, timeout=timeout)
    first = attempt(0.1)
    first.start()
    assert first.wait(5) and "timed out" in first.error
    second = attempt(0.1)
    second.start()
    assert second.wait(5)


# --- staying signed in ------------------------------------------------------

def test_refresh_token_renews_and_rotates(monkeypatch):
    infor, tm = Infor(), manager()
    opened = user(monkeypatch, infor, approve)
    tm.get_token(infor.client)
    for n in (1, 2):
        tm.invalidate(f"tok-{n}")
        assert tm.get_token(infor.client) == f"tok-{n + 1}"
        assert infor.requests[-1]["refresh_token"] == f"ref-{n}"
    assert len(opened) == 1


def test_expired_refresh_token_means_signing_in_again(monkeypatch):
    infor, tm = Infor(), manager()
    opened = user(monkeypatch, infor, approve)
    tm.get_token(infor.client)
    tm.invalidate("tok-1")
    infor.fail = httpx.Response(400, json={"error": "invalid_grant"})

    def act(url, q):
        infor.fail = None
        approve(url, q)
    opened2 = user(monkeypatch, infor, act)
    assert tm.get_token(infor.client) == "tok-3"
    assert len(opened) == len(opened2) == 1


def test_outage_during_refresh_does_not_ask_to_sign_in(monkeypatch):
    infor, tm = Infor(), manager()
    opened = user(monkeypatch, infor, approve)
    tm.get_token(infor.client)
    tm.invalidate("tok-1")
    infor.fail = httpx.Response(503, text="down")
    with pytest.raises(RuntimeError, match="503"):
        tm.get_token(infor.client)
    infor.fail = None
    tm.get_token(infor.client)
    assert infor.requests[-1]["refresh_token"] == "ref-1" and len(opened) == 1


def test_queries_and_exports_share_one_sign_in(tmp_path, monkeypatch):
    path = tmp_path / "any-name.ionapi"
    path.write_text(json.dumps({**BASE, "ru": "http://localhost:1/cb"}))
    monkeypatch.setenv("IONAPI_FILE_TRN", str(path))
    args = ("IONAPI_FILE_TRN", "credentials_trn.ionapi", "COMPASS_BASE_URL_TRN")
    a, b = cc.get_client_for_env(*args), cc.get_client_for_env(*args)
    assert a.tokens is b.tokens and isinstance(a.tokens, cc.BrowserTokenManager)


# --- waiting for a sign-in --------------------------------------------------

def test_unopened_browser_reports_the_address_at_once(monkeypatch):
    infor, tm = Infor(), manager()
    monkeypatch.setattr(web_signin, "open_browser", lambda url: False)
    with pytest.raises(cc.SignInRequired, match="could not be opened.*http://localhost:"):
        tm.get_token(infor.client)


def test_self_test_shows_the_address_and_keeps_waiting(monkeypatch):
    infor, tm = Infor(), manager()
    user(monkeypatch, infor, approve)
    visit = web_signin.open_browser
    monkeypatch.setattr(web_signin, "open_browser", lambda url: False)
    shown = []

    def by_hand(url):  # the user opens the printed address
        shown.append(url)
        visit(url)
    tm.on_sign_in = by_hand
    assert tm.get_token(infor.client) == "tok-1"
    assert len(shown) == 1


def test_waiting_requests_share_one_sign_in_side_by_side(monkeypatch):
    infor, tm = Infor(), manager()
    opened = user(monkeypatch, infor, lambda url, q: None)  # never finishes
    tm.sign_in_wait = 0.5
    errors = []

    def ask():
        try:
            tm.get_token(infor.client)
        except cc.SignInRequired as e:
            errors.append(e)
    threads = [threading.Thread(target=ask) for _ in range(4)]
    t0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(errors) == 4 and len(opened) == 1
    assert time.monotonic() - t0 < 1.5  # one after another would take 2 s
