"""Starts the app, and installs, switches and rolls back its versions from a web page.

This runs from the folder that was unpacked by hand and keeps running while the app itself is
replaced, so the versions page still answers when a new version doesn't start. It holds the web
port: /versions/ is answered here and everything else is passed to the app, which listens only on
this machine. The versions are kept in the data folder. It never needs root rights or systemd, so it works in Docker too.
"""
import base64
import contextlib
import hashlib
import html
import http.client
import io
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import ed25519
from .login import Login
from .store import write_atomic

log = logging.getLogger("versions")
BASE = Path(__file__).resolve().parent.parent


def trusted_key(base):
    """The public key that packages must be signed with. tools/build.sh puts it in the zip that is
    unpacked by hand, and a later package can't change it. Without one, nothing can be uploaded."""
    try:
        return bytes.fromhex((base / "release-key.pub").read_text())
    except (OSError, ValueError):
        return b""


KEY = trusted_key(BASE)
# Runs any version since 1.0 on an inner port. UI_PORT stays the outer one, because the app writes it
# into the phones' files.
RUN = ("import sys; sys.path.insert(0, ''); from app import server as s; real = s.ThreadingHTTPServer; "
       "s.ThreadingHTTPServer = lambda _, handler: real(('127.0.0.1', int(sys.argv[1])), handler); s.main()")
MAX_ZIP, MAX_UNPACKED, MAX_FILES = 20 << 20, 100 << 20, 500
START_WAIT = 40    # seconds for a version to come up
QUIET = 60         # seconds after a firmware file before an update may interrupt downloads
SIGNED = ("MANIFEST", "MANIFEST.sig")
VERSION = re.compile(r"[0-9]{1,3}(\.[0-9]{1,3}){1,2}")


class Problem(Exception):
    """Something to tell the user."""


class AlreadyThere(Problem):
    pass


def check_package(data):
    """Return (version, {name: content}), or raise Problem. Nothing is written before this passes."""
    if len(data) > MAX_ZIP:
        raise Problem("This file is too large to be a version of this app.")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        infos = [i for i in z.infolist() if not i.is_dir()]
        if len(infos) > MAX_FILES or sum(i.file_size for i in infos) > MAX_UNPACKED:
            raise Problem("This file is too large to be a version of this app.")
        files = {}
        for i in infos:
            top, _, name = i.filename.partition("/")
            if (top != "phoneprov" or not name or "\\" in name or name in files
                    or any(part in ("", ".", "..") for part in name.split("/"))):
                raise Problem("This is not a version of this app: it has unexpected file names.")
            if (i.external_attr >> 16) & 0o170000 not in (0, 0o100000):
                raise Problem("This is not a version of this app: it has links in it.")
            files[name] = z.read(i)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, ValueError):
        raise Problem("This file is damaged or not a zip. Try downloading it again.") from None
    return check_files(files), files


def check_files(files):
    """Check the signature and that every file is there and unchanged. Returns the version."""
    if not KEY:
        raise Problem("This installation has no release key, so it can't check packages. The README says how to add one.")
    if not all(n in files for n in SIGNED):
        raise Problem("This file has no signature from this project, so it can't be installed from here.")
    if not ed25519.verify(KEY, files["MANIFEST"], files["MANIFEST.sig"]):
        raise Problem("The signature is wrong, so this file didn't come from this project or was changed. Nothing was installed.")
    listed = dict(reversed(line.split("  ", 1)) for line in files["MANIFEST"].decode().splitlines())
    if listed != {n: hashlib.sha256(c).hexdigest() for n, c in files.items() if n not in SIGNED}:
        raise Problem("Some files in the zip are missing or changed. Nothing was installed.")
    m = re.search(r'VERSION = "([^"]+)"', files.get("app/__init__.py", b"").decode())
    if not m or not VERSION.fullmatch(m.group(1)):
        raise Problem("The version number in this file makes no sense.")
    return m.group(1)


class Launcher:
    def __init__(self, env=os.environ, base=BASE):
        get = env.get
        self.env, self.base = dict(env), Path(base)
        self.data = Path(get("DATA_DIR", "/data"))
        self.home = self.data / "versions"
        self.login = Login(self.env, self.data)
        self.password = secrets.token_urlsafe(32)  # between this and the app, new at each start
        self.port, self.inner = int(get("UI_PORT", "8042")), 0
        self.bind, self.tftp_bind = get("UI_BIND", ""), get("TFTP_BIND", "")
        self.tftp_on = get("TFTP_ENABLED", "true").lower() in ("1", "true", "yes")
        self.child, self.stopping = None, False
        self.lock = threading.Lock()  # held during a change
        self.state = {"state": "idle", "text": ""}

    # --- what is stored ---------------------------------------------------
    def _read(self, name, default=None):
        try:
            return json.loads((self.home / name).read_text())
        except (OSError, ValueError):
            return default

    def _write(self, name, value):
        write_atomic(self.home / name, json.dumps(value).encode(), 0o600)

    def stored(self):
        names = [p.name for p in self.home.iterdir() if VERSION.fullmatch(p.name) and (p / "package.zip").exists()]
        return sorted(names, key=lambda v: [int(n) for n in v.split(".")], reverse=True)

    def current(self):
        """The running version: its number and the folder its code is in."""
        now = self._read("current")
        if now and (Path(now["code"]) / "app/server.py").exists():
            return now
        m = re.search(r'"(.+)"', (self.base / "app/__init__.py").read_text())
        return {"version": m.group(1), "code": str(self.base)}

    def add(self, data, replace=True):
        version, files = check_package(data)
        path = self.home / version / "package.zip"
        if path.exists() and not replace:
            what = "This is the same file." if path.read_bytes() == data else "This file is different from the one that is stored."
            running = " It is the version that is running now." if version == self.current()["version"] else ""
            raise AlreadyThere(f"Version {version} is already here.{running} {what} Replace it?")
        path.parent.mkdir(mode=0o700, exist_ok=True)
        write_atomic(path, data, 0o600)
        write_atomic(path.parent / "notes", files.get("CHANGES", b"").split(b"\n\n")[0], 0o600)
        return version

    def unpack(self, version):
        """Put a stored version's code in place, in a folder of its own. Checks it again first."""
        data = (self.home / version / "package.zip").read_bytes()
        found, files = check_package(data)
        if found != version:
            raise Problem("the stored file is for another version")
        code = self.home / version / ("code-" + hashlib.sha256(data).hexdigest()[:16])
        if str(code) != self.current()["code"]:
            shutil.rmtree(code, ignore_errors=True)
            for name, content in files.items():
                path = code / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
        return {"version": version, "code": str(code)}

    def adopt_base(self):
        """Store the version in the folder this runs from, and use it when it was unpacked there by hand since last time."""
        try:
            manifest = (self.base / "MANIFEST").read_bytes()
            names = [line.split("  ", 1)[1] for line in manifest.decode().splitlines()]
            files = {n: (self.base / n).read_bytes() for n in [*names, *SIGNED]}
            check_files(files)
        except (OSError, ValueError, IndexError, Problem) as exc:
            log.info("the version in %s is not stored: %s", self.base, exc)
            digest = "unsigned"
        else:
            digest = hashlib.sha256(manifest).hexdigest()
        if self._read("base") == digest:
            return
        with contextlib.suppress(FileNotFoundError):
            (self.home / "current").unlink()
        if digest != "unsigned":
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for n, content in files.items():
                    z.writestr("phoneprov/" + n, content)
            version = self.add(buf.getvalue())
            for old in sorted((self.base / "older").glob("*.zip")):
                with contextlib.suppress(Problem):  # so there is something to go back to
                    self.add(old.read_bytes())
            self._write("current", self.unpack(version))
        self._write("base", digest)
        # The last message is about an update from the page, and no longer true.
        self.set("ok", f"Version {self.current()['version']} was installed by hand.")

    # --- running the app --------------------------------------------------
    def start(self, code):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.inner = s.getsockname()[1]
        env = {**self.env, "PHONEPROV_CHILD": "1", "VERSIONS_PORT": "0", "UI_PASSWORD": self.password,
               "PHONEPROV_LOGOUT": "1" if self.login.can_log_out else ""}
        self.child = subprocess.Popen([sys.executable, "-c", RUN, str(self.inner)], cwd=code, env=env, stdin=subprocess.DEVNULL)

    def stop(self):
        child = self.child
        if child and child.poll() is None:
            child.terminate()
            try:
                child.wait(10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()

    def basic(self):
        """How the app is told the password. Every version understands this."""
        return "Basic " + base64.b64encode(b"x:" + self.password.encode()).decode()

    def _get(self, path):
        r = urllib.request.Request(f"http://127.0.0.1:{self.inner}{path}")
        r.add_header("Authorization", self.basic())
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(r, timeout=5) as f:
            return f.read()

    def _tftp_answers(self):
        """Ask the TFTP server for a file that isn't there and see that it says so."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(2)
            s.sendto(b"\0\1phoneprov-check\0octet\0", (self.tftp_bind or "127.0.0.1", 69))
            return s.recv(600)[:2] == b"\0\5"

    def wrong_with(self, version):
        """Wait for the app to come up and return what is wrong, if anything."""
        wrong, end = "it did not start", time.time() + START_WAIT
        while time.time() < end:
            time.sleep(0.5)
            if self.child.poll() is not None:
                return "it stopped right after starting"
            try:
                wrong = "its web page doesn't work"
                if json.loads(self._get("/api/overview"))["version"] != version:
                    continue
                self._get("/")
                self._get("/app.js")
                wrong = "it doesn't send files to the phones"
                if not self.tftp_on or self._tftp_answers():
                    time.sleep(2)
                    return "" if self.child.poll() is None else "it stopped right after starting"
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return wrong

    def downloading(self):
        try:
            return time.time() - json.loads(self._get("/healthz")).get("firmware_sent", 0) < QUIET
        except (OSError, ValueError):
            return False  # 1.4 doesn't say, and a version that doesn't answer has to be replaceable

    # --- switching --------------------------------------------------------
    def set(self, state, text, percent=None, **more):
        self.state = {"state": state, "text": text, "percent": percent, **more}
        log.info("%s", text)
        with contextlib.suppress(OSError):
            self._write("status", self.state)

    def begin(self, version):
        if not VERSION.fullmatch(version) or version not in self.stored():
            raise Problem("That version is not stored here.")
        if self.downloading():
            raise Problem("A phone is downloading its firmware, and stopping that could leave it stuck. Try again in a few minutes.")
        if not self.lock.acquire(blocking=False):
            raise Problem("Another change is still running.")
        self.set("running", "Starting.", 0)
        threading.Thread(target=self._apply, args=(version,), daemon=True).start()

    def _apply(self, version):
        old, saved = self.current(), self.data / "state.json"
        keep = self.home / "state-before.json"
        try:
            self.set("running", f"Checking version {version} and unpacking it.", 10)
            time.sleep(1)  # each step stays up long enough to read
            new = self.unpack(version)
            self.set("running", "Saving a copy of your phones and settings.", 30)
            keep.unlink(missing_ok=True)
            self._write("unfinished", old)
            time.sleep(1)
            self.set("running", f"Switching from version {old['version']} to {version}.", 50)
            self.stop()
            if saved.exists():
                write_atomic(keep, saved.read_bytes(), 0o600)
            self.start(new["code"])
            self.set("running", f"Version {version} is in place. Checking that it works.", 75)
            wrong = self.wrong_with(version)
            if wrong:
                raise Problem(wrong)
            self._write("current", new)
            if new["version"] != old["version"]:
                self._write("before", old["version"])
            (self.home / "unfinished").unlink(missing_ok=True)
            self._tidy(new, version)
            self.set("ok", f"Version {version} is running. Your phones and settings are the same.", 100)
        except Exception as exc:  # whatever it was, the working version comes back
            log.exception("version %s failed", version)
            reason = str(exc) if isinstance(exc, Problem) else f"an unexpected error ({exc})"
            self.set("running", f"Version {version} failed: {reason}. Bringing back {old['version']}.", 85)
            try:
                self._bring_back(old)
                wrong = self.wrong_with(old["version"])
            except Exception as exc2:
                log.exception("could not bring back %s", old["version"])
                wrong = str(exc2)
            back = f"Version {old['version']} is running again." if not wrong else f"Version {old['version']} is back, but {wrong}."
            self.set("failed", f"Version {version} was not installed: {reason}. {back}")
        finally:
            self.lock.release()

    def _bring_back(self, old):
        self.stop()
        keep = self.home / "state-before.json"
        if keep.exists():
            write_atomic(self.data / "state.json", keep.read_bytes(), 0o600)
            keep.unlink()
        (self.home / "unfinished").unlink(missing_ok=True)
        self.start(old["code"])

    def _tidy(self, new, version):
        (self.home / "state-before.json").unlink(missing_ok=True)
        for code in (self.home / version).glob("code-*"):
            if str(code) != new["code"]:
                shutil.rmtree(code, ignore_errors=True)

    # --- main loop --------------------------------------------------------
    def run(self):
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.state = self._read("status", self.state)
        if self.state.get("state") == "running":
            self.state = {"state": "idle", "text": ""}
        cut_short = self._read("unfinished")
        self.adopt_base()
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        try:
            page = ThreadingHTTPServer((self.bind, self.port), make_handler(self))
        except OSError as exc:
            raise SystemExit(f"Can't open web port {self.port}: {exc.strerror}.") from None
        threading.Thread(target=page.serve_forever, daemon=True).start()
        log.info("web page on port %d, versions page at /versions/", self.port)
        try:
            if cut_short:
                self._bring_back(self.current())
                self.set("failed", f"The last change was cut short, so version {self.current()['version']} was brought back.")
            else:
                self.start(self.current()["code"])
            wait = 2
            while True:
                started = time.time()
                while self.child.poll() is None or self.lock.locked():
                    time.sleep(0.5)
                wait = 2 if time.time() - started > 60 else min(wait * 2, 30)
                log.warning("the app stopped by itself, starting it again in %d seconds", wait)
                time.sleep(wait)  # without the lock, so that another version can be picked meanwhile
                with self.lock:
                    if self.child.poll() is not None:
                        self.start(self.current()["code"])
        finally:
            self.stop()


# --- web page ---------------------------------------------------------------

STYLE = """
:root{color-scheme:light dark;--bg:light-dark(#f4f5f3,#161a19);--panel:light-dark(#fff,#1f2524);--ink:light-dark(#1b2322,#e6ebe9);
--soft:light-dark(#5b6765,#9aa7a4);--line:light-dark(#d9dedb,#35403d);--accent:light-dark(#0b6b5d,#5cc9b5);--on:light-dark(#fff,#0c1f1b);--bad:light-dark(#b3261e,#ff9c93)}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,sans-serif}
main{max-width:640px;margin:0 auto;padding:24px 16px}h1{font-size:20px;margin:0 0 4px}h2{font-size:16px;margin:28px 0 8px}
p{margin:0 0 12px}a{color:var(--accent)}.soft{color:var(--soft)}.bad{color:var(--bad)}
input,button{font:inherit;padding:7px 10px;border:1px solid var(--line);border-radius:6px;background:var(--panel);color:var(--ink);min-width:0;max-width:100%}
button{cursor:pointer}button.main{background:var(--accent);border-color:var(--accent);color:var(--on)}button:disabled{opacity:.5;cursor:default}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
#warn,#bar{display:none}.on #warn{display:block;font-weight:600;font-size:17px;margin:0 0 4px}.on #bar{display:block;width:100%;height:14px;margin:12px 0 4px;accent-color:var(--accent)}
#box.on{background:light-dark(#fff3d1,#3a2f12);border:2px solid light-dark(#d79a00,#e0b64a)}#box.on #percent{display:inline}#percent{display:none}
#dots{display:none}#box.on #dots{display:inline-flex;gap:5px;margin-left:10px}#dots i{width:7px;height:7px;border-radius:50%;background:var(--accent);animation:dot 1.2s infinite ease-in-out}
#dots i:nth-child(2){animation-delay:.2s}#dots i:nth-child(3){animation-delay:.4s}@keyframes dot{0%,60%,100%{opacity:.25;translate:0}30%{opacity:1;translate:0 -4px}}
@media(prefers-reduced-motion:reduce){@keyframes dot{0%,100%{opacity:.25}50%{opacity:1}}}
#box p{margin:0}#box{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:12px 14px;margin:16px 0}
ul{list-style:none;margin:0;padding:0}li{display:flex;gap:12px;align-items:center;justify-content:space-between;padding:12px 0;border-top:1px solid var(--line)}
li p{margin:0}li button{white-space:nowrap;flex-shrink:0}.up{display:flex;gap:8px;flex-wrap:wrap}
"""
SCRIPT = """
const $=i=>document.getElementById(i);let running=RUNNING;
const show=(t,bad)=>{$('status').textContent=t;$('status').className=bad?'bad':''};
const box=(on,p)=>{$('box').className=on?'on':'';if(p==null){$('bar').removeAttribute('value');$('percent').textContent=''}else{$('bar').value=p;$('percent').textContent=p+'%'}
 document.title=on?(p==null?'':p+'% ')+'Updating':'Phone provisioning versions'};
const out=$('logout');if(out)out.onclick=async()=>{location.href=JSON.parse(await send('/logout')).url||'/versions/'};
const lock=on=>document.querySelectorAll('button').forEach(b=>b.disabled=on);
async function send(url,body){const r=await fetch(url,{method:'POST',headers:{'X-Requested-With':'phoneprov'},body}).catch(()=>{throw new Error('No answer from the server. If you were logged out, reload the page to log in.')});const t=r.status===401?'You are logged out. Reload the page to log in.':await r.text();if(!r.ok)throw Object.assign(new Error(t),{status:r.status});return t}
const begin=async v=>{lock(true);try{await send('/versions/apply/'+v);running=true;show('Starting.');box(true,0);$('box').scrollIntoView({block:'center'})}catch(e){show(e.message,true);lock(false)}};
document.querySelectorAll('[data-version]').forEach(b=>b.onclick=()=>{if(confirm(b.dataset.ask))begin(b.dataset.version)});
$('upload').onclick=async()=>{const f=$('file').files[0];if(!f)return show('Choose a zip first.',true);lock(true);show('Uploading and checking.');
 try{let v;try{v=await send('/versions/upload',f)}catch(e){if(e.status!==409)throw e;if(!confirm(e.message)){lock(false);return show('Nothing was replaced.')}v=await send('/versions/upload?replace',f)}
  if(confirm('This is version '+v+', and it is genuine and complete. Install it now?'))await begin(v);else location.reload()}
 catch(e){show(e.message,true);lock(false)}};
setInterval(async()=>{if(!running)return;try{const s=await(await fetch('/versions/status')).json();show(s.text,s.state==='failed');box(s.state==='running',s.percent);
 if(s.state!=='running'){running=false;setTimeout(()=>location.reload(),1500)}}catch(e){show('Waiting for the server to answer again.')}},700);
if(running){lock(true);box(true)}
"""


def page(app):
    e = html.escape
    now, before, s, running = app.current()["version"], app._read("before"), app.state, app.lock.locked()
    rows = ""
    for v in app.stored():
        notes = (app.home / v / "notes").read_text() if (app.home / v / "notes").exists() else ""
        ask = f"Switch from version {now} to {v}? Your phones keep working, and this takes a few seconds."
        button = "" if v == now else f'<button data-version="{e(v)}" data-ask="{e(ask)}">{"Go back" if v == before else "Switch"}<span hidden> to {e(v)}</span></button>'
        rows += (f'<li><div><p><b>{e(v)}</b> <span class="soft">{"Running now" if v == now else "Ready"}</span></p>'
                 f'<p class="soft">{e(notes)}</p></div>{button}</li>')
    return f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Phone provisioning versions</title><link rel="icon" href="data:,"><style>{STYLE}</style><main><h1>Phone provisioning versions</h1>
<p class="soft">Version {e(now)} is running.</p><p><a href="/">Back to the phones</a></p>{'<p><button id="logout">Log out</button></p>' if app.login.can_log_out else ''}
<div id="box" class="{'on' if running else ''}"><p id="warn">Working on it. The phones page is away for a few seconds.</p>
<p id="status" role="status" class="{'bad' if s.get('state') == 'failed' else ''}">{e(s.get('text') or 'Nothing has been changed from here yet.')}</p>
<progress id="bar" max="100" aria-label="Progress"></progress><span id="percent" class="soft"></span><span id="dots" aria-hidden="true"><i></i><i></i><i></i></span></div>
<h2>Install a new version</h2><p class="soft">The zip is checked before anything is replaced. If the new version fails to start, the current one comes back by itself. Calls aren’t affected.</p>
<div class="up"><input type="file" id="file" accept=".zip" aria-label="Zip file"><button class="main" id="upload">Upload</button></div>
<h2>Versions</h2><p class="soft">Phones, settings and the password stay the same when you switch.</p><ul>{rows}</ul></main>
<script>{SCRIPT.replace('RUNNING', 'true' if running else 'false')}</script></html>"""


def make_handler(app):
    login = app.login

    class Handler(BaseHTTPRequestHandler):
        server_version, sys_version, timeout = "phoneprov", "", 60

        def log_message(self, *args):
            pass

        def reply(self, code, body="", ctype="text/plain", extra=()):
            body = body.encode()
            self.send_response(code)
            for k, v in (("Content-Type", ctype + "; charset=utf-8"), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                         ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"), *extra):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def allowed(self):
            if login.user(self):
                return True
            self.reply(*login.ask(self))
            return False

        def forward(self):
            """Pass a request to the app and its answer back. The login is checked here, so that it is
            the same for every version. Phones can't log in, and the app decides what they may have."""
            path = self.path.partition("?")[0]
            if path in ("/login", "/logout"):
                return self.reply(*login.answer(self))
            open_to_all = path == "/healthz" or path.startswith("/phone/")
            if not open_to_all:
                if not self.allowed():
                    return
                if self.command != "GET":
                    log.info("%r: %s %s", login.user(self), self.command, path)
            size = self.headers.get("Content-Length", "0")
            if not size.isdecimal() or self.headers.get("Transfer-Encoding"):
                return self.reply(400, "Bad request")
            left, sent = int(size), False
            conn = http.client.HTTPConnection("127.0.0.1", app.inner, timeout=60)
            try:
                conn.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
                for k, v in self.headers.items():
                    if k.lower() not in ("connection", "keep-alive", "expect", "authorization", "cookie"):
                        conn.putheader(k, v)
                if not open_to_all:
                    conn.putheader("Authorization", app.basic())
                conn.putheader("Connection", "close")
                conn.endheaders()
                try:
                    while left and (part := self.rfile.read(min(left, 65536))):
                        conn.send(part)
                        left -= len(part)
                except ConnectionError:
                    pass  # it refused the upload early, the answer says why
                res = conn.getresponse()
                body = res.read()
                self.send_response_only(res.status)
                for k, v in res.getheaders():
                    if k.lower() not in ("connection", "transfer-encoding", "www-authenticate"):
                        self.send_header(k, v)
                sent = True
                self.end_headers()
                self.wfile.write(body)
            except (OSError, http.client.HTTPException) as exc:
                log.debug("%s %s: %s", self.command, self.path, exc)
                if sent:
                    return
                text = "The app is starting. Try again in a few seconds."
                if self.path.startswith("/api/"):
                    self.reply(503, json.dumps({"error": text}), "application/json")
                else:
                    self.reply(503, f'<!doctype html><meta http-equiv="refresh" content="3"><title>Starting</title><p>{text} '
                                    'If this stays, open <a href="/versions/">Versions</a> to go back to another one.</p>', "text/html")
            finally:
                conn.close()

        def do_PUT(self):
            self.forward()

        def do_DELETE(self):
            self.forward()

        def do_GET(self):
            if not re.match(r"/versions(/|$)", self.path):
                return self.forward()
            if not self.allowed():
                return
            if self.path == "/versions/status":
                self.reply(200, json.dumps(app.state), "application/json")
            elif self.path in ("/versions", "/versions/"):
                self.reply(200, page(app), "text/html")
            else:
                self.reply(404, "Not found")

        def do_POST(self):
            if not self.path.startswith("/versions/"):
                return self.forward()
            if not self.allowed():
                return
            # Other sites can't set this header, so they can't use the login.
            if self.headers.get("X-Requested-With") != "phoneprov":
                return self.reply(403, "Request refused.")
            size = self.headers.get("Content-Length", "0")
            if not size.isdecimal() or int(size) > MAX_ZIP:
                return self.reply(413, "This file is too large to be a version of this app.")
            data = self.rfile.read(int(size))
            try:
                log.info("%r: %s", login.user(self), self.path)
                if self.path in ("/versions/upload", "/versions/upload?replace"):
                    if app.lock.locked():
                        raise Problem("Another change is still running.")
                    self.reply(200, app.add(data, self.path != "/versions/upload"))
                elif self.path.startswith("/versions/apply/"):
                    app.begin(self.path[len("/versions/apply/"):])
                    self.reply(200, "started")
                else:
                    self.reply(404, "Not found")
            except AlreadyThere as exc:
                self.reply(409, str(exc))
            except Problem as exc:
                self.reply(400, str(exc))
            except OSError as exc:
                log.exception("file error")
                self.reply(500, f"Can't write the file: {exc.strerror}.")

    return Handler


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    Launcher().run()
