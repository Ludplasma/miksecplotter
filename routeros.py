"""Minimal RouterOS API client (stdlib only). RouterOS 6.43+ login."""
import socket, ssl


class TrapError(Exception):
    pass


def enc_len(n):
    if n < 0x80: return bytes([n])
    if n < 0x4000: return (n | 0x8000).to_bytes(2, "big")
    if n < 0x200000: return (n | 0xC00000).to_bytes(3, "big")
    if n < 0x10000000: return (n | 0xE0000000).to_bytes(4, "big")
    return b"\xf0" + n.to_bytes(4, "big")


class Api:
    def __init__(self, host, port=8728, tls=False, timeout=10):
        s = socket.create_connection((host, port), timeout=timeout)
        if tls:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE  # APs use self-signed certs
            ctx.set_ciphers("ALL:@SECLEVEL=0")
            s = ctx.wrap_socket(s, server_hostname=host)
        self.s = s

    def close(self):
        try: self.s.close()
        except OSError: pass

    def _read(self, n):
        buf = b""
        while len(buf) < n:
            c = self.s.recv(n - len(buf))
            if not c: raise ConnectionError("connection closed")
            buf += c
        return buf

    def _read_len(self):
        b = self._read(1)[0]
        if b < 0x80: return b
        if b < 0xC0: return ((b & 0x3F) << 8) | self._read(1)[0]
        if b < 0xE0: return ((b & 0x1F) << 16) | int.from_bytes(self._read(2), "big")
        if b < 0xF0: return ((b & 0x0F) << 24) | int.from_bytes(self._read(3), "big")
        return int.from_bytes(self._read(4), "big")

    def write(self, words):
        data = b"".join(enc_len(len(w.encode())) + w.encode() for w in words)
        self.s.sendall(data + b"\x00")

    def read_sentence(self):
        words = []
        while True:
            n = self._read_len()
            if n == 0: break
            words.append(self._read(n).decode(errors="replace"))
        attrs = {}
        for w in words[1:]:
            if w.startswith("=") or w.startswith("."):
                k, _, v = w[1:].partition("=") if w[0] == "=" else w.partition("=")
                attrs[k] = v
        return (words[0] if words else ""), attrs

    def login(self, user, password):
        self.write(["/login", "=name=" + user, "=password=" + password])
        self.run_until_done()

    def run_until_done(self):
        rows, err = [], None
        while True:
            t, a = self.read_sentence()
            if t == "!re": rows.append(a)
            elif t == "!trap": err = a.get("message", "trap")
            elif t == "!fatal": raise ConnectionError("fatal")
            elif t == "!done": break
        if err: raise TrapError(err)
        return rows

    def query(self, path, *args):
        """Read-only print of a menu path."""
        self.write([path.rstrip("/") + "/print", *args])
        return self.run_until_done()
