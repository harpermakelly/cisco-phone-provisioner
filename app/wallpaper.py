"""Background pictures for 7941/42/61/62 phones: 320x196, 16 shades of gray."""
import re
import struct
import xml.etree.ElementTree as ET
import zlib

FOLDER = "Desktops/320x196x4"
WIDTH, HEIGHT = 320, 196
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")


def png(pixels, width, height):
    """Pack 8-bit gray pixels as a 4-bit grayscale PNG. The width must be even."""
    levels = bytes((p * 15 + 127) // 255 for p in pixels)
    rows = b"".join(
        b"\0" + bytes(levels[i] << 4 | levels[i + 1] for i in range(y * width, (y + 1) * width, 2))
        for y in range(height))

    def chunk(kind, data):
        return (struct.pack("!I", len(data)) + kind + data
                + struct.pack("!I", zlib.crc32(kind + data)))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack("!IIBBBBB", width, height, 4, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))


def shrink(pixels):
    """Average each 4x4 block, which gives the 80x49 thumbnail."""
    return bytes(sum(pixels[(y + j) * WIDTH + x + i] for j in range(4) for i in range(4)) // 16
                 for y in range(0, HEIGHT, 4) for x in range(0, WIDTH, 4))


class Wallpapers:
    def __init__(self, tftp, publish):
        self.tftp, self.publish = tftp, publish
        self.folder, self.list = tftp / FOLDER, tftp / FOLDER / "List.xml"

    def _items(self):
        """(thumbnail, picture) pairs from List.xml, including any added by hand."""
        try:
            root = ET.fromstring(self.list.read_bytes())
        except (OSError, ET.ParseError):
            return []
        return [(i.get("Image", ""), i.get("URL", "")) for i in root.iter("ImageItem")]

    def _write(self, items):
        root = ET.Element("CiscoIPPhoneImageList")
        for image, url in items:
            ET.SubElement(root, "ImageItem", Image=image, URL=url)
        ET.indent(root, "  ")
        self.publish(f"{FOLDER}/List.xml", ET.tostring(root, encoding="unicode") + "\n")

    @staticmethod
    def _pair(name):
        return f"TFTP:{FOLDER}/TN-{name}.png", f"TFTP:{FOLDER}/{name}.png"

    def names(self):
        prefix = f"TFTP:{FOLDER}/"
        found = [u.removeprefix(prefix).removesuffix(".png") for _, u in self._items()]
        return [n for n in found if _NAME.fullmatch(n) and (self.folder / f"{n}.png").is_file()]

    def add(self, name, pixels):
        name = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-_")[:40]
        if not _NAME.fullmatch(name) or name.startswith("TN-"):
            raise ValueError("Give the picture a name with letters or digits.")
        if len(pixels) != WIDTH * HEIGHT:
            raise ValueError("The picture has the wrong size.")
        items = [i for i in self._items() if i[1] != self._pair(name)[1]]
        if len(items) >= 50:
            raise ValueError("A phone can list 50 pictures at most. Delete one first.")
        self.folder.mkdir(parents=True, exist_ok=True)
        for file, data in ((f"{name}.png", png(pixels, WIDTH, HEIGHT)),
                           (f"TN-{name}.png", png(shrink(pixels), WIDTH // 4, HEIGHT // 4))):
            (self.folder / file).write_bytes(data)
            (self.folder / file).chmod(0o644)
        self._write([*items, self._pair(name)])
        return name

    def read(self, name):
        if name.removeprefix("TN-") not in self.names():
            raise KeyError(name)
        return (self.folder / f"{name}.png").read_bytes()

    def remove(self, name):
        if name not in self.names():
            raise KeyError(name)
        gone = self._pair(name)[1]
        self._write([i for i in self._items() if i[1] != gone])
        for file in (f"{name}.png", f"TN-{name}.png"):
            (self.folder / file).unlink(missing_ok=True)
