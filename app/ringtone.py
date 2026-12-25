"""Ringtones for Cisco 79xx phones: raw u-law at 8 kHz, listed in ringlist.xml."""
import hashlib
import io
import re
import struct
import wave
import xml.etree.ElementTree as ET

# The phone asks for the first when you pick its default ring, and the second for one line's ring.
LISTS = ("ringlist.xml", "DistinctiveRinglist.xml")
STEP, LONGEST = 240, 16080  # samples: the length must be a multiple of STEP
NAME_LIMIT, MOST = 25, 50


def to_ulaw(sample):
    sign, value = (0x80, -sample) if sample < 0 else (0, sample)
    value = min(value, 32635) + 132
    exponent = value.bit_length() - 8
    return ~(sign | exponent << 4 | value >> exponent + 3 & 15) & 0xFF


def from_ulaw(byte):
    byte = ~byte & 0xFF
    value = ((byte & 15) << 3 | 132) << (byte >> 4 & 7)
    return 132 - value if byte & 0x80 else value - 132


class Ringtones:
    def __init__(self, tftp, publish):
        self.tftp, self.publish = tftp, publish

    def _items(self):
        """(name, file) pairs from the list, including any added by hand."""
        try:
            root = ET.fromstring((self.tftp / LISTS[0]).read_bytes())
        except (OSError, ET.ParseError):
            return []
        return [((r.findtext("DisplayName") or "").strip(), (r.findtext("FileName") or "").strip())
                for r in root.iter("Ring")]

    def _write(self, items):
        root = ET.Element("CiscoIPPhoneRingList")
        for name, file in items:
            ring = ET.SubElement(root, "Ring")
            ET.SubElement(ring, "DisplayName").text = name
            ET.SubElement(ring, "FileName").text = file
        ET.indent(root, "  ")
        text = ET.tostring(root, encoding="unicode", short_empty_elements=False) + "\n"
        for name in LISTS:
            self.publish(name, text)

    def _path(self, name):
        file = dict(self._items()).get(name, "")
        path = self.tftp / file
        if not file or "/" in file or "\\" in file or not path.is_file():
            raise KeyError(name)
        return path

    def file(self, name):
        return self._path(name).name

    def raw(self, file):
        """A listed sound file, as the phone plays it."""
        if file not in {self.file(n) for n in self.names()}:
            raise KeyError(file)
        return (self.tftp / file).read_bytes()

    def names(self):
        return [n for n, f in self._items() if f and "/" not in f and (self.tftp / f).is_file()]

    def add(self, name, pcm):
        """Add a ring from 16-bit mono samples at 8 kHz."""
        name = re.sub(r"\s+", " ", re.sub(r"[^\w '&().+-]", "", name, flags=re.ASCII)).strip()
        if not re.search(r"\w", name) or len(name) > NAME_LIMIT:
            raise ValueError(f"Give the ringtone a name of 1 to {NAME_LIMIT} letters or digits.")
        if len(pcm) % 2 or not 0 < len(pcm) // 2 <= LONGEST:
            raise ValueError("A ringtone can be 2 seconds long at most.")
        samples = [s for s, in struct.iter_unpack("<h", pcm)]
        samples += [0] * (-len(samples) % STEP)
        data = bytes(map(to_ulaw, samples))
        items = self._items()
        old = dict(items).get(name)
        if old is None and len(items) >= MOST:
            raise ValueError(f"A phone can list {MOST} ringtones at most. Delete one first.")
        # A new sound gets a new file name, so the phone doesn't keep playing the one it has stored.
        file = f"ring-{hashlib.sha256(name.encode() + data).hexdigest()[:12]}.raw"
        (self.tftp / file).write_bytes(data)
        (self.tftp / file).chmod(0o644)
        self._write([(n, file if n == name else f) for n, f in items] if old is not None else [*items, (name, file)])
        if old and old != file:
            self._discard(old)
        return name

    def _discard(self, file):
        """Delete a sound this app made. Files added by hand stay."""
        if re.fullmatch(r"ring-[0-9a-f]{12}\.raw", file) and file not in dict(map(reversed, self._items())):
            (self.tftp / file).unlink(missing_ok=True)

    def wav(self, name):
        """The sound as the phone plays it, for the browser."""
        out = io.BytesIO()
        with wave.open(out, "wb") as w:
            w.setparams((1, 2, 8000, 0, "NONE", ""))
            w.writeframes(b"".join(struct.pack("<h", from_ulaw(b)) for b in self._path(name).read_bytes()))
        return out.getvalue()

    def remove(self, name):
        file = self._path(name).name
        self._write([i for i in self._items() if i[0] != name])
        self._discard(file)
