"""Phone provisioning web UI. Run with: python3 -m app.server"""
import base64
import hmac
import json
import logging
import os
import re
import signal
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from . import VERSION
from . import phoneconfig as pc
from .login import Login
from .push import USER, Pusher, Unsure
from .store import Store
from .tftp import TftpServer

log = logging.getLogger("web")
STATIC = Path(__file__).parent / "static"
MAX_JSON, MAX_UPLOAD = 1024 * 1024, 100 * 1024 * 1024
MAC_PATH = re.compile(r"/api/phones/([0-9A-F]{12})")


def make_handler(store, password, tftp_on):
    login = Login(password, store.data, os.environ.get("TRUSTED_PROXY", ""))

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version, sys_version = "phoneprov", ""
        timeout = 60

        def log_message(self, fmt, *args):
            log.debug(fmt, *args)

        def _reply(self, status, body, ctype="application/json", extra=()):
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                             "frame-ancestors 'none'")
            if self.close_connection:
                self.send_header("Connection", "close")
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _allowed(self):
            if login.logged_in(self.headers):
                return True
            # The launcher sends the password this way, for its own checks and for people who logged in there.
            kind, _, token = self.headers.get("Authorization", "").partition(" ")
            try:
                given = base64.b64decode(token).partition(b":")[2] if kind == "Basic" else b""
            except ValueError:
                given = b""
            return hmac.compare_digest(given, password.encode())

        def _login_page(self, answer):
            status, body, ctype, extra = answer
            self.close_connection = True  # the body, if any, may not have been read
            self._reply(status, body.encode(), ctype + "; charset=utf-8", extra)

        def _body(self, limit):
            try:
                size = int(self.headers.get("Content-Length", ""))
            except ValueError:
                size = -1
            if not 0 <= size <= limit:
                self.close_connection = True
                raise ValueError("The upload is too large or has no size.")
            return self.rfile.read(size)

        def _json(self):
            data = json.loads(self._body(MAX_JSON) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("Expected an object.")
            return data

        def _run(self, method):
            url = urlsplit(self.path)
            if url.path == "/healthz":
                return self._reply(200, {"ok": True, "firmware_sent": store.firmware_sent})
            # Phones can't log in, so the phone book is open. It holds names and numbers only.
            m = re.fullmatch(r"/phone/directory(?:/(\d{1,3}))?", url.path)
            if m and method == "GET":
                if not store.settings["phonebook_on"]:
                    return self._reply(404, {"error": "Not found."})
                book = store.directory()
                xml = (pc.build_directory(book, int(m.group(1))) if m.group(1)
                       else pc.build_directory_menu(store.directory_url(), len(book)))
                return self._reply(200, xml.encode(), "text/xml; charset=utf-8")
            if url.path.startswith("/phone/") and method == "GET":
                return self._for_phone(url)
            if url.path in ("/login", "/logout"):
                return self._login_page(login.answer(self))
            if not self._allowed():
                return self._login_page(login.ask(self.path))
            # Other sites can't set this header, so they can't make changes through the browser.
            if method != "GET" and self.headers.get("X-Requested-With") != "phoneprov":
                self.close_connection = True
                return self._reply(403, {"error": "Request refused."})
            try:
                status, body = self._route(method, url)
            except pc.Invalid as exc:
                return self._reply(422, {"error": "Some fields need fixing.", "fields": exc.errors})
            except KeyError:
                return self._reply(404, {"error": "Not found."})
            except (ValueError, TypeError, AttributeError) as exc:
                return self._reply(400, {"error": str(exc)})
            except OSError as exc:
                log.exception("file error")
                return self._reply(500, {"error": f"Can't write the file: {exc.strerror}. "
                                                  "Check the TFTP folder's permissions."})
            if isinstance(body, tuple):
                return self._reply(status, *body)
            self._reply(status, body)

        def _for_phone(self, url):
            """What phones fetch when the shared background and ringtone are sent to them."""
            if url.path == "/phone/auth":
                q = parse_qs(url.query)
                good = (q.get("UserID") == [USER]
                        and hmac.compare_digest(q.get("Password", [""])[0].encode(), store.secret.encode()))
                log.info("phone %r asked about a sign-in: %s", q.get("devicename", ["?"])[0][:20],
                         "yes" if good else "no")
                return self._reply(200, b"AUTHORIZED" if good else b"UN-AUTHORIZED", "text/plain")
            m = re.fullmatch(r"/phone/(image|ring)/([^/]+)", unquote(url.path))
            try:
                if m and m.group(1) == "image" and m.group(2).endswith(".png"):
                    body, ctype = store.wallpapers.read(m.group(2)[:-4]), "image/png"
                elif m and m.group(1) == "ring":
                    body, ctype = store.ringtones.raw(m.group(2)), "application/octet-stream"
                else:
                    raise KeyError(url.path)
            except KeyError:
                return self._reply(404, {"error": "Not found."})
            log.info("phone fetched %s", m.group(2))
            self._reply(200, body, ctype)

        def _route(self, method, url):
            path = url.path
            if method == "GET":
                if path in ("/", "/app.js", "/style.css"):
                    name, ctype = {"/": ("index.html", "text/html"),
                                   "/app.js": ("app.js", "text/javascript"),
                                   "/style.css": ("style.css", "text/css")}[path]
                    return 200, ((STATIC / name).read_bytes(), ctype + "; charset=utf-8")
                if path == "/api/overview":
                    return 200, {**store.overview(), "tftp_on": tftp_on,
                                 "password_set": bool(password), "version": VERSION,
                                 "versions_page": bool(os.environ.get("PHONEPROV_CHILD"))}
                if path == "/api/wallpaper":
                    name = parse_qs(url.query).get("name", [""])[0]
                    return 200, (store.wallpapers.read(name), "image/png")
                if path == "/api/ringtone":
                    name = parse_qs(url.query).get("name", [""])[0]
                    return 200, (store.ringtones.wav(name), "audio/wav")
                m = MAC_PATH.fullmatch(path.removesuffix("/import"))
                if m and path.endswith("/import"):
                    phone, notes = store.import_phone(m.group(1))
                    return 200, {"phone": phone, "notes": notes}
            if method == "POST":
                if path == "/api/preview":
                    raw = self._json()
                    text = store.build(pc.clean_phone(raw["phone"]))
                    return 200, {"xml": text if raw.get("reveal") else pc.mask(text)}
                if path == "/api/phones":
                    return 201, store.save_phone(self._json())
                if path == "/api/wallpaper":
                    name = parse_qs(url.query).get("name", [""])[0]
                    pixels = self._body(MAX_JSON)
                    with store.lock:
                        return 201, {"name": store.wallpapers.add(name, pixels)}
                if path == "/api/ringtone":
                    name = parse_qs(url.query).get("name", [""])[0]
                    samples = self._body(MAX_JSON)
                    with store.lock:
                        return 201, {"name": store.ringtones.add(name, samples)}
                if path == "/api/defaults":
                    store.send_again()
                    return 200, {}
                if path == "/api/firmware":
                    name = parse_qs(url.query).get("name", [""])[0]
                    return 200, {"files": store.add_firmware(name, self._body(MAX_UPLOAD))}
            if method == "PUT" and path == "/api/settings":
                return 200, {"changed": store.save_settings(self._json())}
            if method == "DELETE" and path == "/api/wallpaper":
                name = parse_qs(url.query).get("name", [""])[0]
                with store.lock:
                    store.check_unused("default_wallpaper", name)
                    store.wallpapers.remove(name)
                return 200, {}
            if method == "DELETE" and path == "/api/ringtone":
                name = parse_qs(url.query).get("name", [""])[0]
                with store.lock:
                    store.check_unused("default_ring", name)
                    store.ringtones.remove(name)
                return 200, {}
            m = MAC_PATH.fullmatch(path.removesuffix("/restart"))
            if m and method == "POST" and path.endswith("/restart"):
                try:
                    store.restart(m.group(1), force=self._json().get("force") is True)
                except Unsure:
                    return 200, {"unsure": True}
                return 200, {}
            m = MAC_PATH.fullmatch(path)
            if m and method == "PUT":
                if m.group(1) not in store.phones:
                    raise KeyError(path)
                return 200, store.save_phone(self._json(), m.group(1))
            if m and method == "DELETE":
                store.delete_phone(m.group(1))
                return 200, {}
            raise KeyError(path)

        def do_GET(self):
            self._run("GET")

        def do_POST(self):
            self._run("POST")

        def do_PUT(self):
            self._run("PUT")

        def do_DELETE(self):
            self._run("DELETE")

    return Handler


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    env = os.environ.get
    port = int(env("UI_PORT", "8042"))
    store = Store(env("DATA_DIR", "/data"), env("TFTP_DIR", "/tftpboot"), port)
    tftp_on = env("TFTP_ENABLED", "true").lower() in ("1", "true", "yes")
    password = env("UI_PASSWORD", "")

    def on_request(ip, name, result):
        if name == "phoneprov-check":  # the launcher, seeing whether this works
            return
        log.info("tftp %s %s %s", ip, name, result)
        store.record(ip, name, result)

    if tftp_on:
        try:
            TftpServer(store.tftp, on_request, env("TFTP_BIND", ""), on_start=store.started).start()
        except OSError as exc:
            raise SystemExit(f"Can't open TFTP port 69 ({exc.strerror}). Another TFTP server, such "
                             "as tftpd-hpa, may be using it. Stop it, or set TFTP_ENABLED=false.")
    Pusher(store).start()
    if not password:
        log.warning("UI_PASSWORD is not set: anyone on the network can read the SIP passwords")
    server = ThreadingHTTPServer((env("UI_BIND", ""), port), make_handler(store, password, tftp_on))
    log.info("version %s, web UI on port %d, TFTP %s, files in %s", VERSION, port, "on" if tftp_on else "off", store.tftp)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # PID 1 ignores it otherwise
    server.serve_forever()


if __name__ == "__main__":
    from .launcher import main as launch  # runs main() above in a child, from the version in use
    launch()
