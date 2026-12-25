"""Small read-only TFTP server (RFC 1350 with blksize/tsize/timeout options)."""
import logging
import socket
import struct
import threading
from pathlib import Path

log = logging.getLogger("tftp")
RRQ, WRQ, DATA, ACK, ERROR, OACK = 1, 2, 3, 4, 5, 6
MAX_TRANSFERS = 64
RETRIES = 10  # at 2 seconds each, enough for a phone that pauses to write its flash
MAX_PER_PHONE = 4


def resolve(root, name):
    """Map a requested name to a file inside root, or None."""
    root = Path(root).resolve()
    name = name.replace("\\", "/").lstrip("/")
    if not name or "\0" in name:
        return None
    try:
        path = (root / name).resolve()
        if path.is_relative_to(root) and path.is_file():
            return path
        # Phones don't agree on capitals, such as Ringlist.xml and ringlist.xml.
        folder = path.parent
        if folder.is_relative_to(root) and folder.is_dir():
            for other in sorted(folder.iterdir()):
                if other.name.lower() == path.name.lower() and other.resolve().is_relative_to(root) and other.is_file():
                    return other
    except (OSError, ValueError):
        pass
    return None


class TftpServer:
    def __init__(self, root, on_request, bind="", port=69, on_start=lambda name: None):
        self.root, self.on_request, self.bind = root, on_request, bind
        self.on_start = on_start
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((bind, port))
        self.port = self.sock.getsockname()[1]
        self.slots = threading.BoundedSemaphore(MAX_TRANSFERS)
        # (ip, port) -> one entry per running transfer, True once the phone has answered it
        self.active, self.lock = {}, threading.Lock()

    def start(self):
        threading.Thread(target=self._serve, name="tftp", daemon=True).start()

    def close(self):
        self.sock.close()

    def _serve(self):
        while True:
            try:
                packet, addr = self.sock.recvfrom(2048)
            except ConnectionError:
                continue
            except OSError:
                return
            with self.lock:
                # A repeated request is answered by the transfer that's starting. But a phone that
                # restarted mid-download asks again from the same port and needs a fresh one.
                running = self.active.get(addr, [])
                if len(running) >= MAX_PER_PHONE or not all(t["answered"] for t in running):
                    continue
                if not self.slots.acquire(blocking=False):
                    continue
                state = {"answered": False}
                self.active.setdefault(addr, []).append(state)
            threading.Thread(target=self._handle, args=(packet, addr, state), daemon=True).start()

    def _handle(self, packet, addr, state):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.bind((self.bind, 0))
                s.connect(addr)
                self._transfer(s, packet, addr, state)
        except OSError as exc:
            log.info("%s: %s", addr[0], exc)
        finally:
            with self.lock:
                self.active[addr].remove(state)
                if not self.active[addr]:
                    del self.active[addr]
            self.slots.release()

    def _transfer(self, s, packet, addr, state):
        def fail(code, text):
            s.send(struct.pack("!HH", ERROR, code) + text.encode() + b"\0")

        if len(packet) < 4:
            return
        op = struct.unpack("!H", packet[:2])[0]
        if op == WRQ:
            return fail(2, "read only")
        parts = packet[2:].split(b"\0")
        if op != RRQ or len(parts) < 3:
            return fail(4, "bad request")
        name = parts[0].decode("utf-8", "replace")[:200]
        path = resolve(self.root, name)
        if path is None:
            self.on_request(addr[0], name, "missing")
            return fail(1, "file not found")
        data = path.read_bytes()
        self.on_start(name)
        log.info("%s %s started, %d bytes", addr[0], name, len(data))

        raw = [p.decode("ascii", "replace").lower() for p in parts[2:]]
        opts, accepted = dict(zip(raw[::2], raw[1::2])), {}
        size, timeout = 512, 2
        if opts.get("blksize", "").isdecimal() and int(opts["blksize"]) >= 8:
            size = min(int(opts["blksize"]), 1428)  # stays under one Ethernet frame
            accepted["blksize"] = size
        if opts.get("timeout", "").isdecimal() and 1 <= int(opts["timeout"]) <= 30:
            timeout = int(opts["timeout"])
            accepted["timeout"] = timeout
        if "tsize" in opts:
            accepted["tsize"] = len(data)
        s.settimeout(timeout)

        ok = True
        if accepted:
            body = b"".join(f"{k}\0{v}\0".encode() for k, v in accepted.items())
            ok = self._send(s, struct.pack("!H", OACK) + body, 0)
            state["answered"] = ok
        block, pos = 1, 0
        while ok:
            chunk = data[pos:pos + size]
            ok = self._send(s, struct.pack("!HH", DATA, block & 0xFFFF) + chunk, block & 0xFFFF)
            state["answered"] = True
            pos, block = pos + size, block + 1
            if len(chunk) < size:
                break
        self.on_request(addr[0], name, "sent" if ok else "interrupted")

    @staticmethod
    def _send(s, packet, block):
        """Send one packet and wait for its ACK. False if the phone gave up."""
        for _ in range(RETRIES):
            s.send(packet)
            try:
                while True:
                    reply = s.recv(1024)
                    if len(reply) < 4:
                        continue
                    op, got = struct.unpack("!HH", reply[:4])
                    if op == ERROR:
                        return False
                    if op == ACK and got == block:
                        return True
            except socket.timeout:
                continue
            except ConnectionError:
                return False
        return False
