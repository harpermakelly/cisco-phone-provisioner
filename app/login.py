"""The login page, used by the app and by the versions page in front of it.

A login is a cookie that holds its end time and a signature. The key for that is in the data folder,
so a login stays good through restarts and updates. The password is part of what is signed, so
changing it ends every login.

It also works behind an HTTPS proxy that passes on X-Forwarded-Proto, as Caddy does. The cookie is then
only sent over HTTPS. It has a name of its own, because a browser won't let plain HTTP on the same host
name replace a cookie like that.
"""
import hmac
import html
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger("login")
COOKIE, HTTPS_COOKIE = "phoneprov", "__Host-phoneprov"
DAYS = 30
TRIES, WINDOW = 10, 60  # wrong passwords from one address, in this many seconds
MAX_FORM = 4096

PAGE = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Log in · Phone provisioning</title><link rel="icon" href="data:,"><style>
:root{color-scheme:light dark;--bg:light-dark(#f4f5f3,#161a19);--panel:light-dark(#fff,#1f2524);--ink:light-dark(#1b2322,#e6ebe9);
--line:light-dark(#d9dedb,#35403d);--accent:light-dark(#0b6b5d,#5cc9b5);--on:light-dark(#fff,#0c1f1b);--bad:light-dark(#b3261e,#ff9c93)}
*{box-sizing:border-box}body{margin:0;padding:12vh 16px 0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,sans-serif}
form{max-width:340px;margin:0 auto;padding:24px;background:var(--panel);border:1px solid var(--line);border-radius:8px}
h1{font-size:20px;margin:0 0 16px}label{display:block;margin:0 0 4px}.bad{color:var(--bad);margin:0 0 12px}
input,button{font:inherit;width:100%;padding:9px 10px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--ink)}
button{margin-top:16px;cursor:pointer;background:var(--accent);border-color:var(--accent);color:var(--on)}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}</style>
<form method="post" action="/login"><h1>Phone provisioning</h1>WRONG<input type="hidden" name="next" value="NEXT">
<input name="username" autocomplete="username" value="phoneprov" hidden>
<label for="password">Password</label><input type="password" id="password" name="password" autocomplete="current-password" required autofocus>
<button>Log in</button></form></html>"""


class Login:
    def __init__(self, password, data_dir, proxy=""):
        self.proxy = proxy
        self.password, self.wrong, self.lock = password, {}, threading.Lock()
        self.key = self._key(Path(data_dir) / "session-key") if password else b""

    @staticmethod
    def _key(path):
        try:
            with open(path, "xb", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
                f.write(secrets.token_bytes(32))
        except FileExistsError:
            pass
        except OSError as exc:
            log.warning("can't write %s (%s), so a restart ends every login", path, exc.strerror)
        try:
            key = path.read_bytes()
        except OSError:
            key = b""
        return key if len(key) == 32 else secrets.token_bytes(32)

    def _sign(self, end):
        return hmac.new(self.key, f"{end}\n{self.password}".encode(), "sha256").hexdigest()

    def right(self, given):
        return hmac.compare_digest(given.encode(errors="replace"), self.password.encode())

    def logged_in(self, headers):
        if not self.password:
            return True
        # Other apps on this address, such as FreePBX, have their cookies in here too.
        cookies = dict(c.strip().partition("=")[::2] for c in headers.get("Cookie", "").split(";"))
        return any(self._good(cookies.get(name, "")) for name in (COOKIE, HTTPS_COOKIE))

    def _good(self, value):
        end, _, mark = value.partition(".")
        return (end.isascii() and end.isdigit() and len(end) < 12 and int(end) > time.time()
                and hmac.compare_digest(mark.encode(), self._sign(end).encode()))

    @staticmethod
    def _cookie(handler, value, age):
        https = handler.headers.get("X-Forwarded-Proto", "").strip().lower() == "https"
        return ("Set-Cookie", f"{HTTPS_COOKIE if https else COOKIE}={value}; Path=/; Max-Age={age}; HttpOnly; SameSite=Lax"
                + ("; Secure" if https else ""))

    def _who(self, handler):
        """The visitor's address. Only the proxy named in TRUSTED_PROXY is believed about it."""
        ip = handler.client_address[0]
        told = handler.headers.get("X-Forwarded-For", "").rpartition(",")[2].strip()
        return told[:45] if told and ip == self.proxy else ip

    def _blocked(self, ip, add=False):
        now = time.time()
        with self.lock:
            self.wrong = {k: t for k, v in self.wrong.items() if (t := [x for x in v if x > now - WINDOW])}
            if add:
                self.wrong.setdefault(ip, []).append(now)
            return len(self.wrong.get(ip, ())) >= TRIES

    def ask(self, path):
        """The answer for someone who isn't logged in: status, body, type, headers."""
        path = urlsplit(path).path
        if path.startswith("/api/"):
            return 401, json.dumps({"error": "You are logged out. Log in on this page in another tab, then try again here."}), "application/json", []
        if path not in ("/", "/versions", "/versions/", "/login"):
            return 401, "You are logged out. Reload the page to log in.", "text/plain", []
        return self._page(200, path)

    @staticmethod
    def _page(status, next_path, wrong=""):
        next_path = "/versions/" if next_path.startswith("/versions") else "/"
        wrong = f'<p class="bad" role="alert">{html.escape(wrong)}</p>' if wrong else ""
        return status, PAGE.replace("WRONG", wrong).replace("NEXT", next_path), "text/html", []

    def answer(self, handler):
        """Answer /login and /logout. The caller sends what this returns."""
        path, size = urlsplit(handler.path).path, handler.headers.get("Content-Length", "0")
        if path == "/logout":
            if handler.command != "POST" or handler.headers.get("X-Requested-With") != "phoneprov":
                return 403, "Request refused.", "text/plain", []
            return 200, "{}", "application/json", [
                self._cookie(handler, "", 0), ("Set-Cookie", f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")]
        if handler.command != "POST":
            if self.logged_in(handler.headers):
                return 303, "", "text/plain", [("Location", "/")]
            return self._page(200, "/")
        if not size.isdecimal() or int(size) > MAX_FORM:
            return 413, "Request refused.", "text/plain", []
        form = parse_qs(handler.rfile.read(int(size)).decode(errors="replace"), keep_blank_values=True)
        next_path, ip = form.get("next", ["/"])[0], self._who(handler)
        if self._blocked(ip):
            return self._page(429, next_path, "Too many wrong passwords. Wait a minute and try again.")
        if not self.right(form.get("password", [""])[0]):
            self._blocked(ip, add=True)
            log.warning("wrong password from %r", ip)
            return self._page(403, next_path, "That password is wrong.")
        end = str(int(time.time()) + DAYS * 86400)
        return 303, "", "text/plain", [
            ("Location", "/versions/" if next_path == "/versions/" else "/"),
            self._cookie(handler, f"{end}.{self._sign(end)}", DAYS * 86400)]
