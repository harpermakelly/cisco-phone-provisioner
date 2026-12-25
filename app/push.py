"""Sends commands to each phone's own web server: the shared background and ringtone, and a restart.

The config file has no setting for the first two on these models. The phones do accept commands
over HTTP (/CGI/Execute), and ask this app (authenticationURL) whether the sender may do that.
There is no command for a restart, so that one presses the keys Cisco documents: Settings, then **#**.
"""
import base64
import http.client
import logging
import re
import threading
import time
from urllib.parse import quote, urlencode
from xml.sax.saxutils import escape

log = logging.getLogger("push")
USER = "phoneprov"
BOOT = 45  # seconds from fetching its config until a phone is up
WAITS = (30, 60, 120, 300, 900)
SILENT = "The phone doesn't answer."
WORD = {"wallpaper": "background", "ring": "ringtone"}


def command(kind, base, file):
    """The XML for one command. Phones accept 512 characters at most."""
    if kind == "wallpaper":
        url = lambda name: f"<{name}>{escape(base)}/image/{'TN-' if name == 'icon' else ''}{quote(file)}</{name}>"
        body = f"<setBackground><background>{url('image')}{url('icon')}</background></setBackground>"
    else:
        body = f"<setRingTone><ringTone>{escape(base)}/ring/{quote(file)}</ringTone></setRingTone>"
    return '<?xml version="1.0" encoding="UTF-8"?>' + body


def ask(ip, path, secret, port, xml=None):
    """One request to a phone. Returns (status, text)."""
    head = {"Authorization": "Basic " + base64.b64encode(f"{USER}:{secret}".encode()).decode()}
    con = http.client.HTTPConnection(ip, port, timeout=10)
    try:
        if xml is None:
            con.request("GET", path, headers=head)
        else:
            con.request("POST", path, urlencode({"XML": xml}),
                        {**head, "Content-Type": "application/x-www-form-urlencoded"})
        res = con.getresponse()
        answer = res.read(16384).decode("utf-8", "replace")
    finally:
        con.close()
    log.info("%s %s answered %s %s", ip, path, res.status, re.sub(r"\s+", " ", answer)[:600])
    return res.status, answer


def send(ip, xml, secret, port=80):
    """Send one command. Returns "" when the phone accepts it, or what went wrong."""
    try:
        status, answer = ask(ip, "/CGI/Execute", secret, port, xml)
    except (OSError, http.client.HTTPException) as exc:
        log.info("%s: %r", ip, exc)
        return SILENT
    error = re.search(r"<CiscoIPPhoneError[^>]*Number=\"(\d+)\"", answer)
    if status in (401, 403) or error and error.group(1) == "4":
        return "The phone refused the sign-in. Unplug it and plug it back in so it loads its newest config."
    if "personalization is disabled" in answer.lower():
        return "The phone hasn't loaded its newest config yet. Unplug it and plug it back in."
    if status != 200 or error or "<type>" in answer and "success" not in answer.lower():
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", answer)).strip()[:80]
        code = f"error {error.group(1)}" if error else f"status {status}"
        return f"The phone refused it ({code}{': ' + text if text else ''})."
    return ""


class Unsure(Exception):
    """The phone may be on a call, so no digits were sent."""


def settings_open(ip, secret, port):
    """Whether the phone's screen shows its Settings menu. Digits pressed there reach no call."""
    status, answer = ask(ip, "/CGI/ModeInfo", secret, port)
    return status == 200 and bool(re.search(
        r"<PlaneTitle>[^<]*Settings|<FieldName>[^<]*(User Preferences|Network Configuration)", answer, re.I))


def restart(ip, secret, port=80, force=False, pause=0.5):
    """Press Settings, then **#**. Returns "" once the keys are pressed, or what went wrong.

    On a call the digits would be heard as tones. So Settings is only pressed on an idle phone
    (priority 2), and the digits only follow once the menu shows. force skips both checks.
    """
    def press(key, priority=0):
        xml = f'<CiscoIPPhoneExecute><ExecuteItem Priority="{priority}" URL="Key:{key}"/></CiscoIPPhoneExecute>'
        return send(ip, xml, secret, port)

    try:
        if force or not settings_open(ip, secret, port):
            problem = press("Settings", 0 if force else 2)
            if problem:
                return problem
            time.sleep(pause)
            if not force:
                for _ in range(4):
                    if settings_open(ip, secret, port):
                        break
                    time.sleep(pause)
                else:
                    raise Unsure
    except (OSError, http.client.HTTPException) as exc:
        log.info("%s: %r", ip, exc)
        return SILENT
    keys = ("KeyPadStar", "KeyPadStar", "KeyPadPound", "KeyPadStar", "KeyPadStar")
    for i, key in enumerate(keys):
        problem = press(key)
        if problem == SILENT and i == len(keys) - 1:
            return ""  # already going down
        if problem:
            return problem
        time.sleep(pause / 4)
    return ""


class Pusher:
    def __init__(self, store, port=80):
        self.store, self.port = store, port

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            time.sleep(5)
            try:
                self.tick()
            except Exception:
                log.exception("sending defaults")

    def tick(self, now=None):
        for mac, ip, kind, file, key in self.store.due(now or time.time()):
            xml = command(kind, self.store.phone_url(), file)
            problem = send(ip, xml, self.store.secret, self.port)
            self.store.pushed(mac, ip, kind, key, problem, now or time.time())
