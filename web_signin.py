"""Browser sign-in for ION API "Web Application" authorized apps.

Runs the user-facing half of the OAuth2 authorization code flow: opens the
Infor sign-in page in the default browser and collects the one-time code Infor
sends back. The password is only ever typed on the sign-in page itself.

How the code gets back depends on the app's registered Redirect URL (``ru``):
  - http://localhost:<port>/... : Infor redirects the browser straight to the
    small listener started here, so nothing else is needed.
  - anything else: the browser ends up on that address, and the user pastes the
    address into a page served by the same listener.
"""

from __future__ import annotations

import base64
import hashlib
import html
import os
import secrets
import shutil
import socketserver
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler
from typing import Callable
from urllib.parse import parse_qs, urlencode, urlsplit

# How long the browser page stays usable before the attempt is abandoned.
SIGN_IN_TIMEOUT = 300.0
MAX_FORM_BYTES = 16384


def loopback_address(redirect_uri: str) -> tuple[int, str] | None:
    """(port, path) if we can receive this redirect ourselves, else None."""
    u = urlsplit(redirect_uri)
    if u.scheme != "http" or u.hostname not in ("localhost", "127.0.0.1"):
        return None
    return u.port or 80, u.path or "/"


def open_browser(url: str) -> bool:
    """Open *url* without writing to stdout, which carries the MCP protocol."""
    try:
        if sys.platform == "darwin":
            return subprocess.run(
                ["open", url], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
            ).returncode == 0
        if sys.platform == "win32":
            os.startfile(url)  # type: ignore[attr-defined]
            return True
        return webbrowser.open(url)
    except Exception:
        return False


# Where Snap and Flatpak put launchers; often missing from a desktop app's PATH.
LINUX_LAUNCHER_DIRS = (
    "/snap/bin", "/var/lib/flatpak/exports/bin", "~/.local/share/flatpak/exports/bin")
# How long a Linux browser gets to fail (no display, say) before it counts as open.
STARTUP_CHECK = 2.0

PRIVATE_WORDS = ("private", "incognito", "inprivate")

# name -> macOS app, Windows folder and .exe, Linux commands, private-window flag
BROWSERS = {
    "chrome": ("Google Chrome", r"Google\Chrome\Application\chrome.exe",
               ("google-chrome", "google-chrome-stable"), "--incognito"),
    "brave": ("Brave Browser", r"BraveSoftware\Brave-Browser\Application\brave.exe",
              ("brave-browser", "brave"), "--incognito"),
    "ecosia": ("Ecosia Browser", r"EcosiaBrowser\Application\ecosiabrowser.exe",
               ("ecosia", "org.ecosia.Browser"), "--incognito"),  # Snap, Flatpak
    "edge": ("Microsoft Edge", r"Microsoft\Edge\Application\msedge.exe",
             ("microsoft-edge", "microsoft-edge-stable"), "--inprivate"),
    "firefox": ("Firefox", r"Mozilla Firefox\firefox.exe", ("firefox",), "-private-window"),
    "safari": ("Safari", None, (), None),
}


def open_chosen_browser(url: str, choice: str) -> str | None:
    """Open *url* in the browser named by *choice*, such as "brave" or "chrome private".

    Returns None if it opened, or the reason it couldn't.
    """
    words = choice.lower().split()
    private = any(w in PRIVATE_WORDS for w in words)
    # Accept full names too: "Google Chrome", "Brave Browser", "Microsoft Edge".
    names = [w for w in words if w not in (*PRIVATE_WORDS, "google", "microsoft", "browser")]
    if len(names) != 1 or names[0] not in BROWSERS:
        return f"{choice!r} is not a browser this can open (use one of: {', '.join(BROWSERS)})"
    name = names[0]
    mac_app, windows_exe, linux_commands, private_flag = BROWSERS[name]
    # A running Firefox on macOS ignores the flag and just comes to the front.
    if private and (private_flag is None or (name == "firefox" and sys.platform == "darwin")):
        return f"{name} can't be opened in a private window from here"
    args = [private_flag, url] if private else [url]
    try:
        if sys.platform == "darwin":
            # Without -n, an app that is already running ignores --args.
            command = ["open", "-na", mac_app, "--args", *args] if private else [
                "open", "-a", mac_app, url]
            opened = subprocess.run(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=10,
            ).returncode == 0
        elif sys.platform == "win32":
            opened = bool(windows_exe) and _start_windows_browser(windows_exe, args)
        else:
            path = _find_linux_browser(linux_commands)
            opened = bool(path)
            if path:
                process = subprocess.Popen(
                    [path, *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, start_new_session=True)
                try:
                    code = process.wait(STARTUP_CHECK)
                except subprocess.TimeoutExpired:
                    code = 0  # still running
                if code:  # 0 is normal: it handed the page to a running browser
                    return f"{name} closed as soon as it started (exit code {code})"
    except Exception as e:
        return f"{name} could not be opened ({e})"
    return None if opened else f"{name} was not found on this computer"


def _find_linux_browser(commands: tuple[str, ...]) -> str | None:
    extra = os.pathsep.join(map(os.path.expanduser, LINUX_LAUNCHER_DIRS))
    for command in commands:
        path = shutil.which(command) or shutil.which(command, path=extra)
        if path:
            return path
    return None


def _registered_windows_paths(exe_name: str) -> list[str]:
    """Where installers registered *exe_name* (the registry's App Paths)."""
    import winreg

    paths = []
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            value = winreg.QueryValue(
                root, rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}")
        except OSError:
            continue
        paths.append(os.path.expandvars(value.strip().strip('"')))
    return paths


def _start_windows_browser(exe: str, args: list[str]) -> bool:
    folders = (os.environ.get(v) for v in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"))
    paths = [os.path.join(f, exe) for f in folders if f]
    paths += _registered_windows_paths(exe.rsplit("\\", 1)[-1])
    for path in paths:
        # Only full paths: Windows looks for a bare name in the current folder first.
        if not (os.path.isabs(path) and os.path.isfile(path)):
            continue
        try:
            os.startfile(path, "open", " ".join(args))  # type: ignore[attr-defined]
            return True
        except OSError:
            continue
    return False


class _Server(socketserver.ThreadingTCPServer):
    # Plain TCPServer rather than HTTPServer: the latter does a reverse DNS
    # lookup on startup, which can hang for seconds on macOS.
    daemon_threads = True
    # On Windows this option would let two processes share the port.
    allow_reuse_address = sys.platform != "win32"


class BrowserSignIn:
    """One sign-in attempt. ``start()`` it, then ``wait()`` for the outcome."""

    def __init__(
        self,
        authorize_url: str,
        client_id: str,
        redirect_uri: str,
        scopes: list[str],
        exchange: Callable[[str, str], None],
        timeout: float = SIGN_IN_TIMEOUT,
    ):
        """*exchange(code, code_verifier)* swaps the code for tokens, or raises."""
        self._exchange = exchange
        self._timeout = timeout
        self._state = secrets.token_urlsafe(32)
        self._verifier = secrets.token_urlsafe(64)
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._closed = threading.Event()
        self.error: str | None = None
        self.browser_problem: str | None = None

        digest = hashlib.sha256(self._verifier.encode()).digest()
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": self._state,
            "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
            "code_challenge_method": "S256",
        }
        if scopes:
            params["scope"] = " ".join(scopes)
        self.authorize_url = f"{authorize_url}?{urlencode(params)}"

        local = loopback_address(redirect_uri)
        self.needs_paste = local is None
        port, self._callback_path = local or (0, None)
        try:
            self._server = _Server(("127.0.0.1", port), self._handler())
        except OSError as e:
            raise RuntimeError(
                f"Could not start the sign-in listener on port {port} ({e}). Another "
                f"program, or another sign-in, may be using it. Close it and try again, "
                f"or register a Redirect URL with a different port."
            ) from None
        self.port = self._server.server_address[1]
        self.local_url = f"http://localhost:{self.port}/"

    def start(self, browser: str = "") -> bool:
        """Start listening and open the browser. Returns False if it didn't open.

        *browser* is the user's choice (see open_chosen_browser). If it can't be
        used, the default browser opens instead and ``browser_problem`` says why.
        """
        threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
        ).start()
        threading.Thread(target=self._close_when_finished, daemon=True).start()
        if browser.strip():
            self.browser_problem = open_chosen_browser(self.local_url, browser)
            if self.browser_problem is None:
                return True
        return open_browser(self.local_url)

    def wait(self, seconds: float) -> bool:
        """True once the attempt has finished; check ``error`` for the outcome."""
        if not self._done.wait(seconds):
            return False
        # Let the port go before a caller starts another attempt on it.
        self._closed.wait(5)
        return True

    @property
    def finished(self) -> bool:
        return self._done.is_set()

    def _close_when_finished(self) -> None:
        if not self._done.wait(self._timeout):
            self._finish("The sign-in page timed out before sign-in was completed.")
        self._server.shutdown()
        self._server.server_close()
        self._closed.set()

    def _finish(self, error: str | None) -> None:
        with self._lock:
            if not self._done.is_set():
                self.error = error
                self._done.set()

    def _receive(self, query: str) -> tuple[bool, str]:
        """Handle the redirect's query string. Returns (signed_in, message)."""
        q = {k: v[0] for k, v in parse_qs(query).items()}
        # Not ours (stale tab, or another site poking at the port): ignore it and
        # keep waiting for the real one.
        if not secrets.compare_digest(q.get("state", "").encode(), self._state.encode()):
            return False, "That address isn't the one from this sign-in. Go back and try again."
        # The sign-in page's own address, copied before signing in finished.
        if not q.get("code") and not q.get("error"):
            return False, "That address has no sign-in code. Finish signing in, then go back and try again."
        with self._lock:
            if self._done.is_set():
                return False, "This sign-in has already finished. Go back to Claude."
            if q.get("code"):
                try:
                    self._exchange(q["code"], self._verifier)
                    self.error = None
                except Exception as e:
                    self.error = str(e)
            else:
                reason = q.get("error_description") or q["error"]
                self.error = f"Infor did not complete the sign-in: {reason[:300]}"
            self._done.set()
            if self.error:
                return False, self.error
            return True, "You're signed in. You can close this tab and go back to Claude."

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        attempt = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 30

            def log_message(self, *args):  # request lines contain the code
                pass

            def _local_host(self) -> bool:
                """Reject other host names, so a website can't reach us via DNS rebinding."""
                host = self.headers.get("Host", "").lower()
                names = {f"{h}:{attempt.port}" for h in ("localhost", "127.0.0.1")}
                if attempt.port == 80:
                    names |= {"localhost", "127.0.0.1"}
                return host in names

            def _page(self, status: int, message: str, extra: str = "") -> None:
                body = (
                    "<!doctype html><meta charset=utf-8><title>Compass sign-in</title>"
                    "<body style='font:16px system-ui;max-width:38em;margin:4em auto;padding:0 1em'>"
                    f"<h1 style='font-size:1.4em'>Compass sign-in</h1><p>{html.escape(message)}</p>{extra}"
                ).encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(body)

            def _outcome(self, query: str) -> None:
                ok, message = attempt._receive(query)
                self._page(200 if ok else 400, message)

            def do_GET(self):
                url = urlsplit(self.path)
                if not self._local_host():
                    self._page(403, "Not allowed.")
                elif url.path == attempt._callback_path and "state=" in url.query:
                    self._outcome(url.query)
                elif url.path != "/":
                    self._page(404, "Nothing here.")
                elif attempt.needs_paste:
                    self._page(200, "Two steps are needed to sign in.", (
                        f"<p>1. <a href='{html.escape(attempt.authorize_url)}' target=_blank "
                        "rel=noreferrer>Sign in to Infor</a> (opens a new tab).</p>"
                        "<p>2. After you sign in, that tab lands on another page. Copy its full "
                        "address from the address bar and paste it here:</p>"
                        "<form method=post><input name=address autocomplete=off required "
                        "style='width:100%;font:inherit;padding:.4em;box-sizing:border-box'>"
                        "<p><button style='font:inherit;padding:.4em 1em'>Finish sign-in</button></form>"
                    ))
                else:
                    self.send_response(302)
                    self.send_header("Location", attempt.authorize_url)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def do_POST(self):
                if not self._local_host() or not attempt.needs_paste:
                    self._page(403, "Not allowed.")
                    return
                try:
                    length = int(self.headers.get("Content-Length", ""))
                except ValueError:
                    length = -1
                if not 0 <= length <= MAX_FORM_BYTES:
                    self._page(400, "That address is too long.")
                    return
                form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
                address = form.get("address", [""])[0].strip()
                self._outcome(address.partition("?")[2].partition("#")[0])

        return Handler
