import http.client, io, json, os, socket, struct, subprocess, tempfile, threading, time, unittest, urllib.error, urllib.request, zipfile
import base64
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from app import VERSION, ed25519, launcher
from app import phoneconfig as pc
from app.login import Login
from app.push import Pusher, Unsure
from app.server import make_handler
from app.store import Store
from app.tftp import TftpServer

MAC = "001122334455"
LINE = {"type": "line", "extension": "101", "password": 'p<&">1'}
PHONE = {"mac": "00:11:22:33:44:55", "model": "7942", "label": "Kitchen", "buttons": [LINE]}


def fetch(port, name, opts=(), drop_first_ack=False):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(5)
    s.sendto(b"\0\1" + b"\0".join([name.encode(), b"octet", *opts]) + b"\0", ("127.0.0.1", port))
    out, size, expect = b"", 512, 1
    while True:
        p, a = s.recvfrom(4096)
        op, n = struct.unpack("!HH", p[:4])
        if op == 5: s.close(); return n
        if op == 6:
            o = p[2:].split(b"\0"); size = int(dict(zip(o[::2], o[1::2])).get(b"blksize", 512))
            s.sendto(b"\0\4\0\0", a); continue
        if drop_first_ack: drop_first_ack = False; continue
        if n == expect & 0xFFFF: out += p[4:]; expect += 1
        s.sendto(struct.pack("!HH", 4, n), a)
        if len(p) - 4 < size: s.close(); return out


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup)
        self.dir = Path(t.name); self.store = Store(self.dir / "data", self.dir / "tftp")
        self.tftp = self.dir / "tftp"


class ConfigTests(Base):
    def test_round_trip(self):
        p = {**PHONE, "model": "7962", "extras": [], "buttons": [LINE, {"type": "empty"},
             {"type": "speeddial", "number": "*98", "label": "VM"}]}
        saved = self.store.save_phone(p)
        text = (self.tftp / f"SEP{MAC}.cnf.xml").read_text()
        root = pc.parse_xml(text)
        self.assertEqual(root.findtext("sipProfile/sipLines/line/authPassword"), LINE["password"])
        self.assertEqual(root.findtext("loadInformation"), "SIP42.9-4-2SR3-1S")
        back, notes = pc.read_phone(text, MAC, self.store.settings)
        self.assertEqual(notes, [])
        self.assertEqual(self.store.build(pc.clean_phone({**back, "model": "7962"})), text)
        self.assertEqual(saved["mac"], MAC)
        self.assertNotIn("p&lt;", pc.mask(text))

    def test_import_flags_wrong_port(self):
        text = pc.build_phone(pc.clean_phone(PHONE), {**self.store.settings, "sip_port": 5160})
        _, notes = pc.read_phone(text, MAC, self.store.settings)
        self.assertTrue(any("5160" in n for n in notes))

    def test_validation(self):
        for change, field in [({"mac": "123"}, "mac"), ({"buttons": []}, "buttons"),
                              ({"buttons": [LINE] * 3}, "buttons"),
                              ({"buttons": [{**LINE, "extension": "a b"}]}, "buttons.0.extension"),
                              ({"load": "../x"}, "load"), ({"custom_xml": "<device>"}, "custom_xml"),
                              ({"custom_xml": "<!DOCTYPE a><device/>"}, "custom_xml")]:
            with self.subTest(change), self.assertRaises(pc.Invalid) as c:
                pc.clean_phone({**PHONE, **change})
            self.assertIn(field, c.exception.errors)

    def test_settings_rebuild_and_drift_and_backup(self):
        self.store.save_phone(PHONE)
        f = self.tftp / f"SEP{MAC}.cnf.xml"
        self.assertEqual(self.store.save_settings(self.store.settings), 0)
        self.assertEqual(self.store.save_settings({**self.store.settings, "sip_port": 5070}), 1)
        self.assertIn("<sipPort>5070<", f.read_text())
        f.write_text("<device/>")
        self.assertEqual(self.store.overview()["phones"][0]["file"], "changed")
        self.store.save_phone(PHONE, MAC)
        self.store.record("1.1.1.1", f.name, "sent")
        self.assertIn("<device/>", [b.read_text() for b in (self.dir / "data/backups").iterdir()])
        again = Store(self.dir / "data", self.tftp)
        self.assertEqual(again.overview()["phones"][0]["file"], "ok")

    def test_custom_xml_survives_settings_change(self):
        self.store.save_phone({**PHONE, "custom_xml": "<device><a/></device>"})
        self.store.save_settings({**self.store.settings, "sip_port": 5070})
        self.assertEqual((self.tftp / f"SEP{MAC}.cnf.xml").read_text(), "<device><a/></device>")

    def test_rename_mac_and_duplicate(self):
        self.store.save_phone(PHONE)
        with self.assertRaises(pc.Invalid): self.store.save_phone(PHONE)
        self.store.save_phone({**PHONE, "mac": "0" * 12}, MAC)
        self.assertEqual([p.name for p in self.tftp.glob("SEP*")], ["SEP000000000000.cnf.xml"])

    def test_extras_ring_and_directory(self):
        self.store.save_settings({**self.store.settings, "extras": [{"path": "sipProfile/enableVad", "value": "true"}],
                                  "phonebook": [{"name": "Mum & Dad", "number": "(555) 555-0100"}]})
        self.store.save_phone({**PHONE, "buttons": [{**LINE, "ring_idle": "flash"}],
                               "extras": [{"path": "vendorConfig/newThing", "value": "<1>"}]})
        root = pc.parse_xml((self.tftp / f"SEP{MAC}.cnf.xml").read_text())
        self.assertEqual(root.findtext("sipProfile/enableVad"), "true")
        self.assertEqual(root.findtext("vendorConfig/newThing"), "<1>")
        self.assertEqual(root.findtext("sipProfile/sipLines/line/ringSettingIdle"), "2")
        self.assertEqual(root.findtext("directoryURL"), "http://192.0.2.10:8042/phone/directory")
        self.assertEqual(self.store.directory(), [{"name": "Kitchen", "number": "101"}, {"name": "Mum & Dad", "number": "5555550100"}])
        self.assertEqual(self.store.import_phone(MAC)[0]["buttons"][0]["ring_idle"], "flash")
        for bad in ("a b", "sipProfile/sipLines/line", "sipProfile", "../x"):
            with self.assertRaises(pc.Invalid): pc.clean_phone({**PHONE, "extras": [{"path": bad}]})
        book = [{"name": str(i), "number": str(i)} for i in range(33)]
        self.assertEqual(pc.build_directory_menu("u", 33).count("<MenuItem>"), 2)
        self.assertEqual([pc.build_directory(book, p).count("<DirectoryEntry>") for p in (1, 2, 3)], [32, 1, 0])

    def test_length_limits(self):
        ok = {**PHONE, "label": "Front Desk1", "buttons": [{**LINE, "label": "x" * 30, "display_name": "x" * 30, "password": "x" * 30}]}
        self.store.save_phone(ok)
        for change, field in [({"label": "Workshop Phon"[:12]}, "label"),
                              *[({"buttons": [{**LINE, k: "1" * 31}]}, f"buttons.0.{k}")
                                for k in ("label", "display_name", "password", "extension", "auth_name")],
                              ({"buttons": [LINE, {"type": "speeddial", "number": "1", "label": "x" * 31}]}, "buttons.1.label"),
                              ({"extras": [{"path": "sipProfile/phoneLabel", "value": "x"}]}, "extras.0"),
                              ({"custom_xml": "<device><sipProfile><phoneLabel>Workshop Phone</phoneLabel></sipProfile></device>"}, "custom_xml")]:
            with self.subTest(field), self.assertRaises(pc.Invalid) as c: pc.clean_phone({**PHONE, **change})
            self.assertEqual(list(c.exception.errors), [field])
        name = lambda p: pc.parse_xml(self.store.build(p)).findtext("sipProfile/phoneLabel")
        self.assertEqual(name(pc.clean_phone({**PHONE, "label": "", "buttons": [{**LINE, "extension": "1" * 20}]})), "1" * 11)
        self.assertEqual(name({**pc.clean_phone(ok), "label": "Workshop Phone"}), "Workshop Ph")

    def test_limits_are_for_the_7942_only(self):
        long = {"label": "Workshop Phone", "buttons": [{**LINE, "label": "x" * 31, "password": "x" * 32}]}
        with self.assertRaises(pc.Invalid) as c: pc.clean_phone({**PHONE, **long})
        self.assertEqual(set(c.exception.errors), {"label", "buttons.0.label", "buttons.0.password"})
        for model in set(pc.MODELS) - {"7942"}:
            self.store.phones.clear(); self.store.save_phone({**PHONE, **long, "model": model})
            root = pc.parse_xml((self.tftp / f"SEP{MAC}.cnf.xml").read_text())
            self.assertEqual(root.findtext("sipProfile/phoneLabel"), "Workshop Phone")
            self.assertEqual(self.store.overview()["phones"][0]["file"], "restart")

    def test_long_name_from_old_version_or_file(self):
        f = self.tftp / f"SEP{MAC}.cnf.xml"
        self.store.save_phone({**PHONE, "label": "Workshop"})
        bad = f.read_text().replace("<phoneLabel>Workshop<", "<phoneLabel>Workshop Phone<")
        f.write_text(bad)
        self.store.phones[MAC]["label"] = "Workshop Phone"
        self.assertEqual(self.store.overview()["phones"][0]["file"], "toolong")
        phone, notes = self.store.import_phone(MAC)
        self.assertTrue(any("phone name has 14" in n for n in notes))
        with self.assertRaises(pc.Invalid): self.store.save_phone(phone, MAC)
        self.assertEqual(f.read_text(), bad)
        self.store.save_settings(self.store.settings)
        self.assertEqual(self.store.overview()["phones"][0]["file"], "restart")

    def test_restart_state(self):
        name, state = f"SEP{MAC}.cnf.xml", lambda: self.store.overview()["phones"][0]["file"]
        self.store.save_phone(PHONE); self.assertEqual(state(), "restart")
        self.store.record("1.1.1.1", name, "sent"); self.assertEqual(state(), "ok")
        self.store.save_settings({**self.store.settings, "sip_port": 5070}); self.assertEqual(state(), "restart")
        self.store.loaded = {}; self.assertEqual(state(), "ok")  # state from version 1.0

    def test_ringtones(self):
        r = self.store.ringtones
        from app.ringtone import from_ulaw, to_ulaw
        self.assertEqual([to_ulaw(v) for v in (0, -1, 32767, -32768, 1000, -1000)], [0xFF, 0x7F, 0x80, 0x00, 0xCE, 0x4E])
        self.assertTrue(all(from_ulaw(to_ulaw(from_ulaw(b))) == from_ulaw(b) for b in range(256)))
        pcm = struct.pack("<250h", *range(250))
        self.assertEqual(r.add(" Bob's <ring> & co ", pcm), "Bob's ring & co")
        root = pc.ET.fromstring((self.tftp / "ringlist.xml").read_text())
        self.assertEqual(root.findtext("Ring/DisplayName"), "Bob's ring & co")
        file = root.findtext("Ring/FileName")
        self.assertLessEqual(len(file), 25)
        self.assertEqual((self.tftp / file).stat().st_size, 480)
        self.assertEqual((self.tftp / "ringlist.xml").read_text(), (self.tftp / "DistinctiveRinglist.xml").read_text())
        self.assertEqual(r.wav("Bob's ring & co")[:4], b"RIFF")
        r.add("Bob's ring & co", pcm * 2)
        self.assertEqual(len(r.names()), 1); self.assertFalse((self.tftp / file).exists())
        for name, data in (("", pcm), ("x" * 26, pcm), ("ok", b""), ("ok", b"1"), ("ok", bytes(2 * 16081))):
            with self.assertRaises(ValueError): r.add(name, data)
        r.remove("Bob's ring & co"); self.assertEqual(r.names(), []); self.assertEqual(list(self.tftp.glob("ring-*")), [])
        with self.assertRaises(KeyError): r.wav("nope")

    def test_wallpaper(self):
        w = self.store.wallpapers
        folder = self.tftp / "Desktops/320x196x4"; folder.mkdir(parents=True)
        (folder / "List.xml").write_text('<CiscoIPPhoneImageList><ImageItem Image="TFTP:o/t.png" URL="TFTP:o/f.png"/></CiscoIPPhoneImageList>')
        self.assertEqual(w.add("My cat!", bytes(range(256)) * 245), "My-cat")
        self.assertEqual(w.names(), ["My-cat"]); self.assertIn("TFTP:o/f.png", (folder / "List.xml").read_text())
        w.remove("My-cat"); self.assertEqual([p.name for p in folder.iterdir()], ["List.xml"])
        for n, px in (("x", b"1"), ("..", bytes(320 * 196))):
            with self.assertRaises(ValueError): w.add(n, px)
        with self.assertRaises(KeyError): w.read("../../../data/state")

    def test_firmware_zip(self):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            z.writestr("../../evil.sbn", "x"); z.writestr("d/SIP42.x.loads", b"\1\2apps42.x.sbn\0\1jar42sip.x.sbn")
            z.writestr("apps42.x.sbn", "x"); z.writestr("readme.txt", "no")
        self.assertEqual(self.store.add_firmware("f.zip", b.getvalue()),
                         ["SIP42.x.loads", "apps42.x.sbn", "evil.sbn"])
        self.assertFalse((self.dir.parent / "evil.sbn").exists())
        self.assertEqual(self.store.firmware()[0]["missing"], ["jar42sip.x.sbn"])
        with self.assertRaises(ValueError): self.store.add_firmware("a.zip", b"nope")


class TftpTests(Base):
    def setUp(self):
        super().setUp()
        self.srv = TftpServer(self.tftp, self.store.record, "127.0.0.1", 0); self.srv.start()
        self.addCleanup(self.srv.close)

    def test_transfers(self):
        for size in (0, 511, 512, 513, 100_000):
            (self.tftp / "f.sbn").write_bytes(data := bytes(i % 251 for i in range(size)))
            for opts in ((), (b"blksize", b"8192", b"tsize", b"0")):
                with self.subTest(size=size, opts=opts):
                    self.assertEqual(fetch(self.srv.port, "f.sbn", opts), data)

    def test_block_number_wraps(self):
        (self.tftp / "big").write_bytes(data := bytes(8 * 66000))
        self.assertEqual(fetch(self.srv.port, "big", (b"blksize", b"8")), data)

    def test_lost_ack(self):
        (self.tftp / "f").write_bytes(b"hi")
        self.assertEqual(fetch(self.srv.port, "f", drop_first_ack=True), b"hi")

    def test_phone_restarts_mid_download(self):
        """The boot loader asks again from the same port while the old transfer still runs."""
        (self.tftp / "f.sbn").write_bytes(data := bytes(i % 251 for i in range(3000)))
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(1); self.addCleanup(s.close)
        ask = lambda: s.sendto(b"\0\1f.sbn\0octet\0", ("127.0.0.1", self.srv.port))
        ask(); p, old = s.recvfrom(2000); s.sendto(b"\0\4\0\1", old); s.recvfrom(2000)  # stops at block 2
        ask(); out, n, new = b"", 1, None
        while True:
            p, a = s.recvfrom(2000)
            if a == old: continue
            new = new or a; self.assertEqual((a, p[:4]), (new, struct.pack("!HH", 3, n)))
            out += p[4:]; s.sendto(struct.pack("!HH", 4, n), a); n += 1
            if len(p) < 516: break
        self.assertEqual(out, data)

    def test_capitals(self):
        (self.tftp / "ringlist.xml").write_bytes(b"hi")
        self.assertEqual(fetch(self.srv.port, "Ringlist.xml"), b"hi")
        self.assertEqual(fetch(self.srv.port, "nothing.xml"), 1)

    def test_repeated_request_gets_one_transfer(self):
        (self.tftp / "f").write_bytes(b"hi")
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(.5); self.addCleanup(s.close)
        for _ in range(3): s.sendto(b"\0\1f\0octet\0", ("127.0.0.1", self.srv.port))
        s.recvfrom(100)
        with self.assertRaises(TimeoutError): s.recvfrom(100)

    def test_escape_and_discovery(self):
        (self.dir / "secret").write_text("x")
        for n in ("../secret", "/etc/passwd", "../data/state.json", "nope"):
            self.assertEqual(fetch(self.srv.port, n), 1)
        fetch(self.srv.port, f"SEP{MAC}.cnf.xml")
        self.assertEqual(self.store.overview()["found"][0]["mac"], MAC)


class DefaultsTests(Base):
    """The shared background and ringtone, against a stand-in for a phone's web server."""
    def setUp(self):
        super().setUp()
        self.got, self.answer = [], b'<CiscoIPPhoneResponse><ResponseItem URL="" Data="Success" Status="0"/></CiscoIPPhoneResponse>'
        test = self

        self.keys, self.menu, self.screen = [], True, "Your current options"

        class Phone(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200); self.end_headers()
                self.wfile.write(f"<CiscoIPPhoneModeInfo><PlaneTitle>{test.screen}</PlaneTitle></CiscoIPPhoneModeInfo>".encode())

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                test.got.append((self.path, self.headers["Authorization"], parse_qs(body)["XML"][0]))
                item = ET.fromstring(test.got[-1][2].encode()).find("ExecuteItem")
                if item is not None:
                    test.keys.append((item.get("URL")[4:], item.get("Priority")))
                    if item.get("URL") == "Key:Settings" and test.menu: test.screen = "Settings"
                self.send_response(200); self.end_headers(); self.wfile.write(test.answer)

            def log_message(self, *a): pass
        self.phone = ThreadingHTTPServer(("127.0.0.1", 0), Phone)
        threading.Thread(target=self.phone.serve_forever, daemon=True).start()
        self.addCleanup(self.phone.server_close); self.addCleanup(self.phone.shutdown)
        self.push = Pusher(self.store, self.phone.server_port)
        self.store.save_phone(PHONE)
        self.store.wallpapers.add("Logo", bytes(320 * 196)); self.store.ringtones.add("Bell", b"\0\1" * 480)
        self.choose()

    def choose(self, **more):
        self.store.save_settings({**self.store.settings, "default_wallpaper": "Logo", "default_ring": "Bell", **more})

    def boot(self): self.store.record("127.0.0.1", f"SEP{MAC}.cnf.xml", "sent")

    def states(self): return self.store.overview()["phones"][0]["given"]

    def test_sent_once_after_a_restart(self):
        root = pc.parse_xml((self.tftp / f"SEP{MAC}.cnf.xml").read_text())
        self.assertEqual(root.findtext("authenticationURL"), "http://192.0.2.10:8042/phone/auth")
        now = time.time(); self.push.tick(now + 999)
        self.assertEqual((self.got, self.states()["ring"]), ([], "Waiting for a restart"))
        self.boot(); self.push.tick(now + 5); self.assertEqual(self.got, [])
        self.push.tick(now + 60)
        self.assertEqual(self.states(), {"wallpaper": "Set", "ring": "Set"})
        path, auth, xml = self.got[0]
        self.assertEqual((path, base64.b64decode(auth[6:]).decode()), ("/CGI/Execute", f"phoneprov:{self.store.secret}"))
        back = ET.fromstring(xml.encode()).find("background")
        self.assertEqual(back.findtext("icon"), "http://192.0.2.10:8042/phone/image/TN-Logo.png")
        self.assertTrue(all(len(x[2]) <= 512 for x in self.got))
        again = Store(self.dir / "data", self.tftp); self.assertEqual(again.due(now + 999), [])
        self.boot(); self.push.tick(now + 999); self.assertEqual(len(self.got), 2)  # the phone's own choice stays

    def test_sent_again_when_needed(self):
        now = time.time(); self.boot(); self.push.tick(now + 60)
        self.store.wallpapers.add("Logo", b"\xff" * 320 * 196)
        self.push.tick(now + 60); self.assertEqual(len(self.got), 3)
        self.store.record("127.0.0.1", "cnu42.9-4-2ES26.sbn", "sent")
        self.push.tick(now + 30); self.assertEqual(len(self.got), 3)  # never while firmware loads
        self.push.tick(now + 200); self.assertEqual(len(self.got), 5)
        self.store.send_again(); self.push.tick(now + 200); self.assertEqual(len(self.got), 7)

    def test_refusals_are_shown_and_retried(self):
        self.answer = b'<CiscoIPPhoneError Number="4"/>'
        now = time.time(); self.boot(); self.push.tick(now + 60); self.push.tick(now + 61)
        self.assertEqual(len(self.got), 2); self.assertIn("refused the sign-in", self.states()["ring"])
        self.answer = b"<x><type>success</type></x>"; self.push.tick(now + 95)
        self.assertEqual(self.states()["ring"], "Set")
        self.phone.shutdown(); self.phone.server_close(); self.store.send_again(); self.push.tick(now + 95)
        self.assertIn("doesn't answer", self.states()["ring"])

    def test_older_files_are_updated_at_start(self):
        path = self.tftp / f"SEP{MAC}.cnf.xml"; new = path.read_text()
        self.assertEqual(pc.parse_xml(new).findtext("phonePersonalization"), "1")
        self.boot()
        old = new.replace("  <phonePersonalization>1</phonePersonalization>\n", ""); self.assertNotEqual(old, new)
        self.store._publish(path.name, old); self.store.loaded[MAC] = self.store.hashes[path.name]; self.store._save()
        again = Store(self.dir / "data", self.tftp)
        self.assertEqual((path.read_text(), again._file_state(MAC)), (new, "restart"))
        path.write_text(old); Store(self.dir / "data", self.tftp); self.assertEqual(path.read_text(), old)  # by hand

    def test_choices_are_checked(self):
        with self.assertRaises(pc.Invalid): self.choose(default_ring="Nope")
        with self.assertRaises(pc.Invalid): self.choose(web_access=False)
        with self.assertRaises(ValueError): self.store.check_unused("default_ring", "Bell")
        self.choose(default_wallpaper="", default_ring="")
        self.assertIn("/phone/auth</authenticationURL>", (self.tftp / f"SEP{MAC}.cnf.xml").read_text())
        self.choose(default_wallpaper="", default_ring="", web_access=False)
        self.assertIn("<authenticationURL></authenticationURL>", (self.tftp / f"SEP{MAC}.cnf.xml").read_text())


    def restart(self, **more): self.store.restart(MAC, port=self.phone.server_port, **more)

    def state(self): return self.store.overview()["phones"][0]["restart"]

    def test_restart(self):
        with self.assertRaisesRegex(ValueError, "address"): self.restart()
        self.boot()
        with self.assertRaisesRegex(ValueError, "just started"): self.restart()
        self.assertEqual(self.keys, []); self.store.booted.clear(); self.restart()
        star, pound = ("KeyPadStar", "0"), ("KeyPadPound", "0")
        self.assertEqual(self.keys, [("Settings", "2"), star, star, pound, star, star])
        self.assertEqual(self.state(), "busy")
        with self.assertRaisesRegex(ValueError, "already"): self.restart()
        self.store.restarts[MAC] -= 999; self.assertEqual(self.state(), "failed")
        self.boot(); self.assertEqual(self.state(), "")
        self.store.booted.clear(); self.store.started("x.sbn")
        with self.assertRaisesRegex(ValueError, "firmware"): self.restart()

    def test_no_digits_during_a_call(self):
        self.boot(); self.store.booted.clear(); self.menu = False
        with self.assertRaises(Unsure): self.restart()
        self.assertEqual((self.keys, self.state()), ([("Settings", "2")], ""))
        self.restart(force=True); self.assertEqual(len(self.keys), 7)
        self.store.restarts.clear(); self.answer = b'<CiscoIPPhoneError Number="4"/>'
        with self.assertRaisesRegex(ValueError, "sign-in"): self.restart(force=True)
        self.phone.shutdown(); self.phone.server_close()
        with self.assertRaisesRegex(ValueError, "doesn't answer"): self.restart()
        self.assertEqual(self.state(), "")

    def test_one_phones_own_access(self):
        def saved(**more):
            self.store.save_phone({**PHONE, **more}, MAC)
            root = pc.parse_xml((self.tftp / f"SEP{MAC}.cnf.xml").read_text())
            return root.findtext("commonProfile/phonePassword"), root.findtext("vendorConfig/webAccess")
        self.choose(admin_password="1234")
        self.assertEqual(saved(), ("1234", "0"))
        self.assertEqual(saved(password_mode="own", admin_password="99", web_page="off"), ("99", "1"))
        self.boot(); self.assertEqual(self.states()["ring"], "Its web page is off")
        self.assertEqual(self.store.due(time.time() + 999), [])
        self.assertEqual(self.store.import_phone(MAC)[0]["admin_password"], "99")
        self.assertEqual(saved(password_mode="none", admin_password="99"), ("", "0"))
        self.store.save_phone({**PHONE, "dnd": "off"}, MAC)
        self.assertIn("<softKeyFile>softkeys-nodnd.xml<", (self.tftp / f"SEP{MAC}.cnf.xml").read_text())
        self.assertEqual(self.store.import_phone(MAC)[0]["dnd"], "off")
        saved(); self.assertNotIn("softKeyFile", (self.tftp / f"SEP{MAC}.cnf.xml").read_text())
        keys = ET.fromstring((self.tftp / "softkeys-nodnd.xml").read_bytes())
        used = {k.get("keyID") for k in keys.iter("softKey")}
        self.assertLessEqual(used, {k.get("keyID") for k in keys.iter("softKeyDef")}); self.assertNotIn("DND", used)
        self.assertEqual(len(keys.findall("softKeySets/softKeySet")), 11)
        for bad in ({"dnd": "x"}, {"password_mode": "own"}, {"password_mode": "x"}, {"web_page": "x"}):
            with self.assertRaises(pc.Invalid): saved(**bad)


class WebTests(Base):
    def setUp(self):
        super().setUp()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store, "pw", True))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close); self.addCleanup(self.srv.shutdown)

    def call(self, method, path, body=None, auth="pw", xhr=True):
        r = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_port}{path}", method=method,
                                   data=None if body is None else json.dumps(body).encode())
        if auth: r.add_header("Authorization", "Basic " + base64.b64encode(f"x:{auth}".encode()).decode())
        if xhr: r.add_header("X-Requested-With", "phoneprov")
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(r) as f: return f.status, json.load(f)
        except urllib.error.HTTPError as e: return e.code, json.load(e)

    def test_phones_fetch_without_the_page_password(self):
        self.store.wallpapers.add("Logo", bytes(320 * 196)); self.store.ringtones.add("Bell", b"\0\1" * 480)
        def get(path):
            try:
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"http://127.0.0.1:{self.srv.server_port}/phone/{path}") as f: return f.read()
            except urllib.error.HTTPError as e: return e.code
        self.assertEqual(get(f"auth?UserID=phoneprov&Password={self.store.secret}&devicename=SEP{MAC}"), b"AUTHORIZED")
        for bad in ("auth", "auth?UserID=phoneprov&Password=x", f"auth?UserID=x&Password={self.store.secret}"):
            self.assertEqual(get(bad), b"UN-AUTHORIZED")
        self.assertEqual(get("image/Logo.png")[:4], b"\x89PNG"); self.assertEqual(get("image/TN-Logo.png")[:4], b"\x89PNG")
        self.assertEqual(len(get("ring/" + self.store.ringtones.file("Bell"))), 480)
        for bad in ("image/x.png", "ring/ringlist.xml", "ring/..%2Fdata%2Fstate.json", f"ring/SEP{MAC}.cnf.xml", "nope"):
            self.assertEqual(get(bad), 404)

    def test_api(self):
        self.assertEqual(self.call("GET", "/api/overview", auth=None)[0], 401)
        self.assertEqual(self.call("GET", "/api/overview", auth="no")[0], 401)
        self.assertEqual(self.call("POST", "/api/phones", PHONE, xhr=False)[0], 403)
        self.assertEqual(self.call("POST", "/api/phones", PHONE)[0], 201)
        self.assertEqual(self.call("POST", "/api/phones", {**PHONE, "mac": "x"})[1]["fields"].keys(), {"mac"})
        xml = self.call("POST", "/api/preview", {"phone": PHONE})[1]["xml"]
        self.assertIn("••••••", xml)
        self.assertEqual(self.call("GET", f"/api/phones/{MAC}/import")[1]["phone"]["label"], "Kitchen")
        self.assertEqual(self.call("PUT", f"/api/phones/{MAC}", {**PHONE, "label": "Den"})[1]["label"], "Den")
        self.assertEqual(self.call("DELETE", f"/api/phones/{MAC}")[0], 200)
        self.assertEqual(self.call("DELETE", f"/api/phones/{MAC}")[0], 404)
        self.assertEqual(self.call("POST", "/api/preview", {"phone": []})[0], 400)


class LoginTests(Base):
    """The launcher decides who gets in, in front of an app that knows only a password in the header, like every version."""
    def serve(self, handler):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start(); self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
        return srv.server_port

    def front(self, **env):
        """A launcher with these settings. What it passes on is noted in self.seen."""
        self.seen = seen = []
        class App(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                seen.append((self.path, self.headers["Authorization"], self.headers["Cookie"]))
                ok = self.path in ("/healthz", "/phone/auth") or self.headers["Authorization"] == app.basic()
                self.send_response(200 if ok else 401)
                if not ok: self.send_header("WWW-Authenticate", "Basic")
                self.end_headers(); self.wfile.write(b"{}")
            do_PUT = do_GET
        app = launcher.Launcher({"DATA_DIR": str(self.store.data), **env}); app.home.mkdir(exist_ok=True)
        app.inner = self.serve(App)
        return self.serve(launcher.make_handler(app))

    def ask(self, port, method, path, body=None, cookie="", source="127.0.0.1", **headers):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10, source_address=(source, 0))
        c.request(method, path, body, {"Cookie": 'PHPSESSID=a b; odd="; x=[1]; ' + cookie, **headers})
        r = c.getresponse(); text = r.read().decode(errors="replace"); c.close()
        self.assertIsNone(r.headers["WWW-Authenticate"])
        return r.status, text, r.headers

    def test_password(self):
        port = self.front(UI_PASSWORD="p& w")
        ask = lambda *a, **k: self.ask(port, *a, **k)
        self.assertIn('type="password"', ask("GET", "/")[1])
        self.assertEqual([ask("GET", p)[0] for p in ("/api/overview", "/app.js", "/healthz", "/phone/auth")], [401, 401, 200, 200])
        self.assertEqual(ask("PUT", "/api/settings", "{}", **{"X-Requested-With": "phoneprov"})[0], 401)
        self.assertEqual(ask("POST", "/login", "password=no")[0], 403)
        status, _, h = ask("POST", "/login", "username=x&password=p%26+w&next=%2F%2Fevil.example")
        self.assertEqual((status, h["Location"]), (303, "/"))
        self.assertIn("HttpOnly; SameSite=Lax", h["Set-Cookie"])
        good = h["Set-Cookie"].split(";")[0]
        self.assertEqual(ask("GET", "/api/overview", cookie=good)[0], 200)
        self.assertEqual(ask("GET", "/login", cookie=good)[0], 303)
        end, mark = good.split("=")[1].split(".")
        for bad in (f"phoneprov={int(end) + 1}.{mark}", f"phoneprov=1.{mark}", "phoneprov=x", f"phoneprov={end}.é".encode().decode("latin-1")):
            self.assertEqual(ask("GET", "/api/overview", cookie=bad)[0], 401)
        self.assertEqual(ask("POST", "/logout")[0], 403)
        self.assertIn("Max-Age=0", ask("POST", "/logout", **{"X-Requested-With": "phoneprov"})[2]["Set-Cookie"])
        self.assertEqual({ask("POST", "/login", "password=no")[0] for _ in range(9)}, {403})
        self.assertEqual(ask("POST", "/login", "password=p%26+w")[0], 429)
        self.assertEqual(ask("GET", "/api/overview", cookie=good)[0], 200)
        self.assertTrue(all(a is None for p, a, _ in self.seen if p in ("/healthz", "/phone/auth")))
        self.assertEqual({c for *_, c in self.seen}, {None})
        self.assertIn('value="/versions/"', self.ask(port, "GET", "/versions/")[1])
        self.assertIn("Install a new version", self.ask(port, "GET", "/versions/", cookie=good)[1])
        self.assertEqual(self.ask(port, "GET", "/api/x", Authorization="Basic " + base64.b64encode(b"x:p& w").decode())[0], 401)

    def test_behind_an_https_proxy(self):
        port = self.front(UI_PASSWORD="pw", TRUSTED_PROXY="127.0.0.1")
        def login(password, ip, **more): return self.ask(port, "POST", "/login", "password=" + password, **{"X-Forwarded-For": ip, **more})
        cookie = login("pw", "10.0.0.1", **{"X-Forwarded-Proto": "https"})[2]["Set-Cookie"]
        self.assertTrue(cookie.startswith("__Host-phoneprov=") and cookie.endswith("; Secure") and "Path=/;" in cookie)
        self.assertEqual(self.ask(port, "GET", "/api/overview", cookie=cookie.split(";")[0])[0], 200)
        self.assertNotIn("Secure", login("pw", "10.0.0.1")[2]["Set-Cookie"])
        for _ in range(10): login("no", "1.2.3.4, 10.0.0.2")
        self.assertEqual([login("pw", ip)[0] for ip in ("10.0.0.2", "10.0.0.3")], [429, 303])
        port = self.front(UI_PASSWORD="pw")
        for n in range(10): login("no", f"10.0.0.{n}")
        self.assertEqual(login("pw", "10.0.0.77")[0], 429)

    def test_login_by_the_proxy(self):
        port = self.front(AUTH_PROXY="127.0.0.1, 10.9.9.9", UI_PASSWORD="pw", LOGOUT_URL="https://auth.example.com/logout", TRUSTED_PROXY="127.0.0.2")
        who, xhr = {"Remote-User": "sam"}, {"X-Requested-With": "phoneprov"}
        pages = ("/", "/api/overview", "/app.js", "/versions/", "/versions/status", "/login", "/nope")
        for p in pages[:5]: self.assertEqual(self.ask(port, "GET", p, **who)[0], 200, p)
        self.assertEqual(self.ask(port, "GET", "/login", **who)[0], 303)
        self.assertEqual(json.loads(self.ask(port, "POST", "/logout", **who, **xhr)[1])["url"], "https://auth.example.com/logout")
        self.assertEqual(self.ask(port, "POST", "/versions/upload", b"junk", **who, **xhr)[0], 400)
        self.assertEqual(self.ask(port, "POST", "/versions/upload", b"junk", **who)[0], 403)
        # Straight to the page, with everything a visitor could make up, or through the proxy without a name.
        end = str(int(time.time()) + 60); old = Login({"UI_PASSWORD": "pw"}, self.store.data)
        fake = {**who, **xhr, "X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1", "Forwarded": "for=127.0.0.1", "X-Forwarded-Proto": "https",
                "Authorization": "Basic " + base64.b64encode(b"x:pw").decode()}
        cookie = f"phoneprov={end}.{old._sign(end)}"; before = len(self.seen)
        for p in pages:
            self.assertEqual(self.ask(port, "GET", p, cookie=cookie, source="127.0.0.2", **fake)[0], 403, p)
            self.assertEqual(self.ask(port, "GET", p, cookie=cookie)[0], 403, p)
            self.assertEqual(self.ask(port, "GET", p, **{"Remote-User": " "})[0], 403, p)
        for p in ("/login", "/versions/upload", "/versions/apply/1.0", "/api/phones"):
            self.assertEqual(self.ask(port, "POST", p, "password=pw", cookie=cookie, source="127.0.0.2", **fake)[0], 403, p)
        self.assertEqual(self.ask(port, "PUT", "/api/settings", "{}", source="127.0.0.2", **fake)[0], 403)
        for p in ("//api/overview", "/phone/../api/overview", "/%61pi/overview", "/healthz/"):
            self.assertIn(self.ask(port, "GET", p, source="127.0.0.2", **fake)[0], (401, 403), p)
        self.assertTrue(all(a is None for _, a, _ in self.seen[before:]))
        with socket.create_connection(("127.0.0.1", port)) as c:  # two names
            c.sendall(b"GET /api/overview HTTP/1.1\r\nHost: x\r\nRemote-User: sam\r\nRemote-User: admin\r\n\r\n")
            self.assertIn(b" 403 ", c.recv(200).split(b"\r\n")[0] + b" ")
        # Phones are let through as before.
        for p in ("/healthz", "/phone/auth"): self.assertEqual(self.ask(port, "GET", p, source="127.0.0.2")[0], 200)

    def test_closed_without_settings(self):
        for env in ({}, {"AUTH_PROXY": "example.com", "UI_PASSWORD": "pw"}, {"AUTH_PROXY": "127.0.0.0/8"}):
            port = self.front(**env)
            for p in ("/", "/api/overview", "/versions/"): self.assertEqual(self.ask(port, "GET", p, **{"Remote-User": "sam"})[0], 403)
            self.assertEqual(self.ask(port, "POST", "/login", "password=")[0], 403)
            self.assertEqual(self.ask(port, "GET", "/phone/auth")[0], 200)

    def test_ends_with_the_password(self):
        a, b, c = (Login({"UI_PASSWORD": p}, self.store.data) for p in ("one", "one", "two"))
        end = str(int(time.time()) + 60); h = {"Cookie": f"phoneprov={end}.{a._sign(end)}"}
        self.assertEqual([x._has_cookie(h) for x in (a, b, c)], [True, True, False])
        self.assertEqual((self.store.data / "session-key").stat().st_mode & 0o777, 0o600)


PACKAGE = b""


def setUpModule():
    """Build a package the way tools/build.sh does for a release, with a key only used here."""
    global PACKAGE
    root = Path(__file__).parent.parent
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        subprocess.run(["bash", root / "tools/build.sh", t / "p.zip"], check=True, stdout=subprocess.DEVNULL,
                       env={**os.environ, "RELEASE_KEY": str(t / "key.pem")})
        PACKAGE = (t / "p.zip").read_bytes()
    launcher.KEY = bytes.fromhex(zipfile.ZipFile(io.BytesIO(PACKAGE)).read("phoneprov/release-key.pub").decode())


def rezip(change=lambda files: None, link=False):
    """The signed package, altered."""
    z = zipfile.ZipFile(io.BytesIO(PACKAGE)); files = {i.filename: z.read(i) for i in z.infolist() if not i.is_dir()}
    change(files); buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as out:
        for n, c in files.items():
            i = zipfile.ZipInfo(n); i.external_attr = (0o120777 if link and n.endswith("README.md") else 0o100644) << 16
            out.writestr(i, c)
    return buf.getvalue()


class VersionTests(unittest.TestCase):
    def test_signature_rfc8032(self):
        key = bytes.fromhex("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c")
        sig = bytes.fromhex("92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
                            "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00")
        self.assertTrue(ed25519.verify(key, b"\x72", sig))
        self.assertFalse(ed25519.verify(key, b"\x73", sig))
        for i in (0, 31, 32, 63):
            self.assertFalse(ed25519.verify(key, b"\x72", sig[:i] + bytes([sig[i] ^ 1]) + sig[i + 1:]))

    def test_packages(self):
        self.assertEqual(launcher.check_package(PACKAGE)[0], VERSION)
        self.assertEqual(launcher.check_package(rezip())[0], VERSION)
        bad = {
            "changed": rezip(lambda f: f.update({"phoneprov/app/server.py": b"evil"})),
            "added": rezip(lambda f: f.update({"phoneprov/app/json.py": b"evil"})),
            "missing": rezip(lambda f: f.pop("phoneprov/app/tftp.py")),
            "unsigned": rezip(lambda f: f.pop("phoneprov/MANIFEST.sig")),
            "manifest": rezip(lambda f: f.update({"phoneprov/MANIFEST": f["phoneprov/MANIFEST"] + b"\n"})),
            "outside": rezip(lambda f: f.update({"phoneprov/../../x": b""})),
            "other": rezip(lambda f: f.update({"x": b""})),
            "link": rezip(link=True), "cut": PACKAGE[:5000], "text": b"hello",
        }
        for name, data in bad.items():
            with self.subTest(name), self.assertRaises(launcher.Problem): launcher.check_package(data)

    def test_install_by_hand_replaces_the_last_message(self):
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup); t = Path(t.name)
        zipfile.ZipFile(io.BytesIO(PACKAGE)).extractall(t)
        app = launcher.Launcher({"DATA_DIR": str(t / "data")}, t / "phoneprov"); app.home.mkdir(parents=True)
        old = "Version 1.0 is running."
        app.set("ok", old); app.adopt_base()
        self.assertEqual(app._read("status")["text"], f"Version {VERSION} was installed by hand.")
        app.set("ok", old); app.adopt_base()  # a normal restart keeps it
        self.assertEqual(app.state["text"], old)

    def test_other_keys_are_refused(self):
        good = launcher.KEY; self.addCleanup(setattr, launcher, "KEY", good)
        launcher.KEY = bytes([good[0] ^ 1]) + good[1:]
        with self.assertRaisesRegex(launcher.Problem, "signature is wrong"): launcher.check_package(PACKAGE)
        launcher.KEY = launcher.trusted_key(Path("/nowhere"))
        with self.assertRaisesRegex(launcher.Problem, "no release key"): launcher.check_package(PACKAGE)

    def test_page(self):
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup)
        app = launcher.Launcher({"DATA_DIR": t.name, "UI_PASSWORD": "pw"}); app.home.mkdir()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), launcher.make_handler(app))
        threading.Thread(target=srv.serve_forever, daemon=True).start(); self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
        login = app.login; end = str(int(time.time()) + 60)
        def call(path, body=None, auth="pw", xhr=True):
            r = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}{path}", data=body)
            if auth == "pw": r.add_header("Cookie", f"phoneprov={end}.{login._sign(end)}")
            if xhr: r.add_header("X-Requested-With", "phoneprov")
            try:
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(r) as f: return f.status, f.read().decode()
            except urllib.error.HTTPError as e: return e.code, e.read().decode()
        self.assertIn('type="password"', call("/versions/", auth="no")[1])
        self.assertEqual(call("/versions/upload", PACKAGE, auth="no")[0], 401)
        self.assertEqual(call("/versions/upload", PACKAGE, xhr=False)[0], 403)
        self.assertEqual(call("/versions/upload", b"junk")[0], 400)
        self.assertEqual(app.stored(), [])
        self.assertEqual(call("/versions/upload", PACKAGE), (200, VERSION))
        self.assertEqual(call("/versions/upload", PACKAGE)[0], 409)
        self.assertEqual(call("/versions/upload?replace", PACKAGE)[0], 200)
        self.assertEqual(call("/versions/apply/9.9", b"")[0], 400)
        self.assertEqual(call("/versions/apply/..", b"")[0], 400)
        self.assertIn(VERSION, call("/versions/")[1])


if __name__ == "__main__":
    unittest.main()
