"""Saved settings and phones, and the files they produce in the TFTP folder."""
import hashlib
import io
import json
import os
import re
import secrets
import tempfile
import threading
import time
import zipfile
from collections import deque
from pathlib import Path

from . import phoneconfig as pc, push
from .push import BOOT, WAITS, WORD
from .ringtone import Ringtones
from .wallpaper import Wallpapers

FIRMWARE_EXT = (".loads", ".sbn", ".sb2", ".jar")
MAX_UNPACKED = 200 * 1024 * 1024
KEEP_BACKUPS = 20
RESTART = 180  # seconds a phone gets to come back and ask for its config
_SEP = re.compile(r"SEP([0-9A-F]{12})\.cnf\.xml")


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def write_atomic(path, data, mode):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class Store:
    def __init__(self, data_dir, tftp_dir, ui_port=8042):
        self.data, self.tftp = Path(data_dir), Path(tftp_dir)
        self.data.mkdir(parents=True, exist_ok=True)
        self.tftp.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.events = deque(maxlen=300)
        self.seen, self.ip_mac = {}, {}
        self.firmware_sent = 0  # when a phone last fetched firmware, an update waits for that
        self.path = self.data / "state.json"
        state = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.settings = {**pc.DEFAULT_SETTINGS, **state.get("settings", {})}
        self.phones = state.get("phones", {})
        self.hashes = state.get("hashes", {})
        # What each phone last downloaded, to tell which ones still need a restart.
        self.loaded = state.get("loaded", {})
        # What each phone was last given as background and ringtone, so a choice made on the
        # phone afterwards stays.
        self.given = state.get("given", {})
        self.addresses = state.get("addresses", {})
        self.secret = state.get("secret") or secrets.token_hex(12)
        self.tries = {}  # (mac, kind) -> [failures, time of the next try, problem]
        self.ui_port = ui_port
        self.wallpapers = Wallpapers(self.tftp, self._publish)
        self.ringtones = Ringtones(self.tftp, self._publish)
        self.booted = {}  # mac -> when it last fetched its config
        self.restarts = {}  # mac -> when the keys were pressed
        self._refresh()

    def _refresh(self):
        """Bring files written by an older version up to date. Ones edited by hand stay."""
        self._publish(pc.SOFTKEY_FILE, pc.build_softkeys())
        for mac, phone in self.phones.items():
            name = pc.filename(mac)
            path = self.tftp / name
            if (not phone.get("custom_xml") and path.exists()
                    and _digest(path.read_bytes()) == self.hashes.get(name)):
                self._publish(name, self.build(phone))
        self._save()

    # --- saving -----------------------------------------------------------
    def _save(self):
        state = {"settings": self.settings, "phones": self.phones, "hashes": self.hashes,
                 "loaded": self.loaded,
                 "given": self.given, "addresses": self.addresses, "secret": self.secret}
        write_atomic(self.path, json.dumps(state, indent=2).encode(), 0o600)

    def _backup(self, path):
        folder = self.data / "backups"
        folder.mkdir(mode=0o700, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        write_atomic(folder / f"{path.name}.{stamp}-{time.time_ns() % 10**6:06d}",
                     path.read_bytes(), 0o600)
        for old in sorted(folder.glob(path.name + ".*"))[:-KEEP_BACKUPS]:
            old.unlink()

    def _publish(self, name, text):
        """Write a generated file for the phones, keeping a copy of what it replaces."""
        path, data = self.tftp / name, text.encode()
        if path.exists() and path.read_bytes() != data:
            self._backup(path)
        write_atomic(path, data, 0o644)
        digest, mac = _digest(data), _SEP.fullmatch(name)
        if mac and self.hashes.get(name) != digest:
            self.loaded.setdefault(mac.group(1), "")
        self.hashes[name] = digest

    def directory_url(self, settings=None):
        s = settings or self.settings
        if not s["phonebook_on"]:
            return ""
        return f"{self.phone_url(s)}/directory"

    def phone_url(self, settings=None):
        s = settings or self.settings
        return f"http://{s['app_address'] or s['pbx_address']}:{self.ui_port}/phone"

    def build(self, phone, settings=None):
        s = settings or self.settings
        auth = f"{self.phone_url(s)}/auth" if pc.web_on(phone, s) else ""
        return pc.build_phone(phone, s, self.directory_url(s), auth)

    def directory(self):
        """Everyone in the phone book: the phones set up here, then the extra contacts."""
        with self.lock:
            book = []
            for p in self.phones.values():
                line = next((b for b in p["buttons"] if b["type"] == "line"), None)
                if line:
                    book.append({"name": p["label"] or line["display_name"] or line["extension"],
                                 "number": line["extension"]})
            return sorted(book + self.settings["phonebook"], key=lambda e: e["name"].lower())

    def save_phone(self, raw, original_mac=None):
        phone = pc.clean_phone(raw)
        with self.lock:
            mac = phone["mac"]
            if mac != original_mac and mac in self.phones:
                raise pc.Invalid({"mac": "A phone with this MAC is already set up."})
            if not (self.tftp / "dialplan.xml").exists():
                self._publish("dialplan.xml", pc.build_dialplan(self.settings))
            self._publish(pc.filename(mac), self.build(phone))
            self.phones[mac] = phone
            if original_mac and original_mac != mac and original_mac in self.phones:
                self._remove(original_mac)
            self._save()
            return phone

    def _remove(self, mac):
        path = self.tftp / pc.filename(mac)
        if path.exists():
            self._backup(path)
            path.unlink()
        self.phones.pop(mac, None)
        self.hashes.pop(pc.filename(mac), None)
        self.loaded.pop(mac, None)
        self.given.pop(mac, None)
        self.addresses.pop(mac, None)

    def delete_phone(self, mac):
        with self.lock:
            if mac not in self.phones:
                raise KeyError(mac)
            self._remove(mac)
            self._save()

    def save_settings(self, raw):
        """Save settings and rebuild every phone. Returns how many files changed."""
        settings = pc.clean_settings(raw)
        with self.lock:
            missing = {key: "Pick one from the list." for key, names in (
                ("default_wallpaper", self.wallpapers.names()), ("default_ring", self.ringtones.names()))
                if settings[key] and settings[key] not in names}
            if missing:
                raise pc.Invalid(missing)
            self.tries.clear()
            self.settings, changed = settings, 0
            self._publish("dialplan.xml", pc.build_dialplan(settings))
            for mac, phone in self.phones.items():
                if phone.get("custom_xml"):
                    continue
                before = self.hashes.get(pc.filename(mac))
                self._publish(pc.filename(mac), self.build(phone, settings))
                changed += before != self.hashes[pc.filename(mac)]
            self._save()
            return changed

    # --- the shared background and ringtone ---------------------------------
    def _wanted(self, phone):
        """kind -> (file, key). The key changes with the content, so a new picture is sent again."""
        out, s = {}, self.settings
        if not pc.web_on(phone, s):
            return out
        try:
            if s["default_wallpaper"] and phone["model"] in pc.GRAY_SCREENS:
                data = self.wallpapers.read(s["default_wallpaper"])
                out["wallpaper"] = (s["default_wallpaper"] + ".png",
                                    f"{s['default_wallpaper']} {_digest(data)[:12]}")
        except KeyError:
            pass
        try:
            if s["default_ring"]:
                file = self.ringtones.file(s["default_ring"])
                out["ring"] = (file, file)
        except KeyError:
            pass
        return out

    def due(self, now):
        """Commands to send now, as (mac, ip, kind, file, key)."""
        with self.lock:
            if now - self.firmware_sent < 60:
                return []
            out = []
            for mac, phone in self.phones.items():
                ip = self.addresses.get(mac)
                if not ip or self._file_state(mac) == "restart":
                    continue
                for kind, (file, key) in self._wanted(phone).items():
                    if (self.given.get(mac, {}).get(kind) != key
                            and now >= self.tries.get((mac, kind), (0, 0))[1]):
                        out.append((mac, ip, kind, file, key))
            return out

    def pushed(self, mac, ip, kind, key, problem, now):
        with self.lock:
            if mac not in self.phones:
                return
            failures, _, before = self.tries.pop((mac, kind), (0, 0, ""))
            if problem:
                self.tries[mac, kind] = (failures + 1, now + WAITS[min(failures, len(WAITS) - 1)], problem)
            else:
                self.given.setdefault(mac, {})[kind] = key
                self._save()
            if not problem or problem != before:
                self.events.append({"time": int(now), "ip": ip, "mac": mac, "file": WORD[kind],
                                    "result": problem or "set on the phone"})

    def send_again(self):
        with self.lock:
            self.given.clear()
            self.tries.clear()
            self._save()

    def _given_state(self, mac, phone):
        out = {}
        if not pc.web_on(phone, self.settings):
            return dict.fromkeys(WORD, "Its web page is off")
        for kind, (_, key) in self._wanted(phone).items():
            tried = self.tries.get((mac, kind))
            out[kind] = ("Set" if self.given.get(mac, {}).get(kind) == key
                         else "Waiting for a restart" if self._file_state(mac) == "restart" or mac not in self.addresses
                         else tried[2] if tried and tried[2] else "Sending soon")
        return out

    # --- restarting ---------------------------------------------------------
    def restart(self, mac, force=False, port=80):
        """Restart one phone. Raises ValueError with the reason when it can't, or push.Unsure."""
        with self.lock:
            if mac not in self.phones:
                raise KeyError(mac)
            now, ip = time.time(), self.addresses.get(mac)
            if not ip:
                raise ValueError("This app doesn't know the phone's address yet. Unplug it and plug it back in once.")
            if now - self.firmware_sent < 60:
                raise ValueError("A phone is loading firmware. Try again in a minute.")
            if self._restarting(mac, now):
                raise ValueError("This phone is already restarting.")
            if now - self.booted.get(mac, 0) < BOOT:
                raise ValueError("This phone has just started. Try again in a minute.")
            self.restarts[mac] = now
        problem = "Not restarted."
        try:
            problem = push.restart(ip, self.secret, port, force)
            if problem == push.SILENT:
                problem += " Check that it's on and that its web page is on."
        finally:
            with self.lock:
                if problem:
                    self.restarts.pop(mac, None)
                elif mac in self.restarts:  # else it is back already
                    self.restarts[mac] = time.time()
        with self.lock:
            self.events.append({"time": int(time.time()), "ip": ip, "mac": mac, "file": "restart",
                                "result": problem or "keys pressed"})
        if problem:
            raise ValueError(problem)

    def _restarting(self, mac, now):
        return mac in self.restarts and now - self.restarts[mac] < RESTART

    def _restart_state(self, mac):
        if mac not in self.restarts:
            return ""
        return "busy" if self._restarting(mac, time.time()) else "failed"

    def check_unused(self, kind, name):
        if self.settings[kind] == name:
            raise ValueError(f"{name} is set for all phones. Pick another one in Settings first.")

    # --- reading ----------------------------------------------------------
    def _file_state(self, mac):
        path = self.tftp / pc.filename(mac)
        if not path.exists():
            return "missing"
        data = path.read_bytes()
        digest = _digest(data)
        try:
            if pc.too_long(pc.parse_xml(data.decode("utf-8", "replace")),
                           self.phones[mac]["model"]):
                return "toolong"
        except ValueError:
            pass  # a broken file edited by hand is reported as changed below
        if digest != self.hashes.get(path.name):
            return "changed"
        return "ok" if self.loaded.get(mac, digest) == digest else "restart"

    def overview(self):
        with self.lock:
            phones = [{**p, "file": self._file_state(m), "restart": self._restart_state(m), "seen": self.seen.get(m),
                       "given": self._given_state(m, p)}
                      for m, p in self.phones.items()]
            found = {}
            for path in self.tftp.iterdir():
                m = _SEP.fullmatch(path.name)
                if m and m.group(1) not in self.phones:
                    found[m.group(1)] = {"mac": m.group(1), "has_file": True}
            for mac, seen in self.seen.items():
                if mac not in self.phones:
                    found.setdefault(mac, {"mac": mac, "has_file": False})["seen"] = seen
            for f in found.values():
                f.setdefault("seen", None)
            return {
                "settings": self.settings,
                "phones": sorted(phones, key=lambda p: (p["label"].lower(), p["mac"])),
                "found": sorted(found.values(), key=lambda f: f["mac"]),
                "firmware": self.firmware(), "wallpapers": self.wallpapers.names(),
                "ringtones": self.ringtones.names(),
                "directory": self.directory(),
                "events": list(reversed(self.events)),
                "models": pc.MODELS, "limits": pc.LIMITS, "timezones": pc.TIMEZONES,
                "date_formats": pc.DATE_FORMATS, "codecs": pc.CODECS,
            }

    def import_phone(self, mac):
        path = self.tftp / pc.filename(mac)
        if not path.exists():
            raise KeyError(mac)
        phone, notes = pc.read_phone(path.read_text("utf-8", "replace"), mac, self.settings)
        if mac in self.phones:
            for key in ("extras", "web_page", "password_mode", "admin_password"):
                if key in self.phones[mac]:
                    phone[key] = self.phones[mac][key]
        return phone, notes

    # --- firmware ---------------------------------------------------------
    def firmware(self):
        names = {p.name for p in self.tftp.iterdir() if p.is_file()}
        out = []
        for name in sorted(n for n in names if n.endswith(".loads")):
            content = (self.tftp / name).read_bytes()[:65536]
            parts = sorted({m.decode() for m in
                            re.findall(rb"[A-Za-z0-9][A-Za-z0-9_.-]*\.(?:sbn|sb2)", content)})
            out.append({"name": name[:-6], "boot": name.startswith("term"),
                        "files": parts, "missing": [p for p in parts if p not in names]})
        return out

    def add_firmware(self, name, data):
        """Store one firmware file, or the firmware files inside a zip."""
        name = os.path.basename(name.replace("\\", "/"))
        files = {}
        if name.lower().endswith(".zip"):
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    infos = [i for i in z.infolist() if i.filename.lower().endswith(FIRMWARE_EXT)]
                    if sum(i.file_size for i in infos) > MAX_UNPACKED:
                        raise ValueError("The zip is too large.")
                    for i in infos:
                        files[os.path.basename(i.filename.replace("\\", "/"))] = z.read(i)
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError):
                raise ValueError("That zip can't be opened.") from None
        elif name.lower().endswith(FIRMWARE_EXT):
            files[name] = data
        files = {n: d for n, d in files.items() if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", n)}
        if not files:
            raise ValueError("No firmware found. Use the Cisco zip, or .loads, .sbn and .jar files.")
        with self.lock:
            for n, d in files.items():
                write_atomic(self.tftp / n, d, 0o644)
        return sorted(files)

    # --- TFTP activity ----------------------------------------------------
    def started(self, name):
        if name.lower().endswith(FIRMWARE_EXT):
            self.firmware_sent = time.time()

    def record(self, ip, name, result):
        self.started(name)
        now = int(time.time())
        with self.lock:
            m = re.search(r"SEP([0-9A-F]{12})", name)
            if m:
                self.ip_mac[ip] = m.group(1)
            mac = self.ip_mac.get(ip)
            if mac:
                if mac not in self.seen and len(self.seen) >= 500:
                    self.seen.pop(next(iter(self.seen)))
                self.seen[mac] = {"ip": ip, "time": now}
            if mac in self.phones and result == "sent" and name.lower().endswith(".sbn") and self.given.pop(mac, None):
                self._save()  # new firmware or a factory reset, so the phone has lost its choices
            sent = _SEP.fullmatch(name.lstrip("/"))
            if sent and result == "sent" and sent.group(1) in self.phones:
                digest = _digest((self.tftp / sent.group(0)).read_bytes())
                self.booted[mac] = now
                self.restarts.pop(mac, None)
                for kind in WORD:
                    self.tries[mac, kind] = (0, now + BOOT, "")
                if self.addresses.get(mac) != ip:
                    self.addresses = {m: a for m, a in self.addresses.items() if a != ip} | {mac: ip}
                    self._save()
                if self.loaded.get(sent.group(1)) != digest:
                    self.loaded[sent.group(1)] = digest
                    self._save()
            self.events.append({"time": now, "ip": ip, "mac": mac, "file": name, "result": result})
