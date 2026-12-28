"""Showing what Claude made: files in the preview panel, and web apps that run in a container.

Pages from a chat are not trusted. They get an address nobody can guess, run in a sandbox without access to
Qubane's page, and can load nothing from elsewhere: the browser is on Windows, so it could reach your home network."""

import contextlib
import html
import itertools
import mimetypes
import os
import posixpath
import queue
import re
import secrets
import socket
import socketserver
import struct
import subprocess
import threading
import urllib.parse

from . import inside
from .sandbox import SAFE_PATH, SandboxError

LIBRARIES = "https://cdnjs.cloudflare.com https://cdn.jsdelivr.net https://unpkg.com https://esm.sh https://cdn.tailwindcss.com https://fonts.googleapis.com https://fonts.gstatic.com"
APP_PORTS = 10          # apps of all chats that can be open at the same time
MOST_WAITING = 64 << 20  # of what an app sends, when it doesn't listen to "wait"
ENOUGH, LOW = 8 << 20, 1 << 20


class Previews:
    """Addresses like /preview/<token>/name, each for one folder of a chat, one page's text, or Qubane's own pages for drawings and Word files."""

    def __init__(self, box, drawings, word):
        self.box, self.known, self.lock = box, {}, threading.Lock()
        self.drawing, self.word = self._add({"files": drawings}), self._add({"files": word})

    def _add(self, what):
        token = secrets.token_urlsafe(24)
        with self.lock:
            self.known[token] = what
            for old in list(self.known)[2:-60]:  # the first two are Qubane's own
                del self.known[old]
        return token

    def page(self, cid, path=None, text=None, libraries=False):
        """Returns the address of a page: a file in the chat's container with everything beside it, or a text."""
        if text is not None:
            return "/preview/%s/page.html" % self._add({"text": text, "libraries": libraries, "chat": cid})
        path = posixpath.normpath(path if path.startswith("/") else "/workspace/" + path)
        return "/preview/%s/%s" % (self._add({"cid": cid, "folder": posixpath.dirname(path), "libraries": libraries, "chat": cid}), urllib.parse.quote(posixpath.basename(path)))

    def get(self, token, path, host):
        """Returns (data, headers), or None."""
        what = self.known.get(token)
        path = posixpath.normpath("/" + urllib.parse.unquote(path))[1:]
        if not what or not path or path.startswith(".."):
            return None
        offline = bool(what.get("chat")) and self.box.offline(what["chat"])
        if "text" in what:
            if path != "page.html":
                return None
            data = what["text"].encode("utf-8", "replace")
        elif "files" in what:
            file = os.path.join(what["files"], path)
            if "/" in path or not os.path.isfile(file):
                return None
            with open(file, "rb") as f:
                data = f.read()
        else:
            try:
                data = self.box.read_file(what["cid"], posixpath.join(what["folder"], path), most_mb=100)
            except SandboxError:
                return None
        if offline and path.lower().endswith((".html", ".htm", ".xhtml", ".svg")):
            data = without_prerender(data)
        kind = {".js": "text/javascript", ".mjs": "text/javascript", ".wasm": "application/wasm", ".svg": "image/svg+xml", ".json": "application/json"}.get(
            os.path.splitext(path)[1].lower()) or mimetypes.guess_type(path)[0] or "application/octet-stream"
        if kind.startswith("text/") or kind in ("application/json",):
            kind += "; charset=utf-8"
        base = "http://%s/preview/%s/" % (host, token)
        more = " " + LIBRARIES if what.get("libraries") and not offline else ""
        rules = "sandbox; default-src 'none'; style-src 'unsafe-inline' %s; img-src data: %s; font-src data: %s; media-src data: %s; base-uri 'none'; form-action 'none'; frame-ancestors 'self'" % (base, base, base, base) if offline else ("sandbox allow-scripts allow-modals allow-pointer-lock; default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval' 'wasm-unsafe-eval' blob: {b}{m}; style-src 'unsafe-inline' {b}{m}; "
                 "img-src data: blob: {b}{m}; font-src data: {b}{m}; media-src data: blob: {b}; connect-src data: blob: {b}{m}; worker-src blob: {b}; frame-src 'none'; form-action 'none'; base-uri 'none'; "
                 "frame-ancestors 'self'").format(b=base, m=more)
        others = "".join(' "%s/*"' % at for at in re.findall(r"https://[^\s/]+", more))
        return data, {"Content-Type": kind, "Content-Security-Policy": rules, "Connection-Allowlist": "(response-origin%s)%s" % (others, "; redirects=allow" if others else ""), "Access-Control-Allow-Origin": "*", "Cross-Origin-Resource-Policy": "cross-origin",
                      "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store", "X-DNS-Prefetch-Control": "off"}


def without_prerender(data):
    """A page without links that a browser loads ahead, wherever they lead. New ones obey Connection-Allowlist, but older ones no rule at all."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        data = data.decode("utf-16", "replace").encode()
    if "prerender" not in html.unescape(data.decode("utf-8", "replace")).lower():
        return data
    return re.sub(rb"<((?:[\w.-]+:)?)link(?=[\s/>])(?!\s+rel=[\"']?stylesheet[\"'\s/>])", rb"<\1no-link", data, flags=re.I)


class Tunnel:
    """Connections to ports inside a container, all through one "docker exec". The container's network needs no opening
    for that, and programs that only listen on their own localhost can be reached too."""

    def __init__(self, container):
        self.proc = subprocess.Popen(["docker", "exec", "-i", "-e", "PATH=" + SAFE_PATH, container, "/usr/bin/python3", "-I", "-c", inside.RELAY],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.numbers, self.lock, self.open_ones = itertools.count(1), threading.Lock(), {}
        threading.Thread(target=self._read, daemon=True).start()

    def alive(self):
        return self.proc.poll() is None

    def close(self):
        self.proc.kill()
        self.proc.wait()

    def send(self, n, kind, data=b""):
        with self.lock:
            self.proc.stdin.write(struct.pack(">IBI", n, kind, len(data)) + data)
            self.proc.stdin.flush()

    def _read(self):
        out = self.proc.stdout
        try:
            while len(head := out.read(9)) == 9:
                n, kind, size = struct.unpack(">IBI", head)
                if size > 1 << 16:
                    self.proc.kill()  # this isn't from the relay
                    break
                data = out.read(size) if size else b""
                there = self.open_ones.get(n)
                if there and kind in (4, 5):  # the app reads an upload slower than it comes
                    there.go.clear() if kind == 4 else there.go.set()
                    if n not in self.open_ones:  # closed meanwhile
                        there.go.set()
                elif there:
                    if kind == 2:
                        there.go.set()
                    there.waiting += len(data)
                    if there.waiting > ENOUGH and not there.paused:  # whoever reads this is slow, such as a download that waits for a name
                        there.paused = True
                        threading.Thread(target=there.tell, args=(4,), daemon=True).start()
                    there.inbox.put((kind, data) if there.waiting < MOST_WAITING else (2, b""))
        except (OSError, ValueError):
            pass
        for there in list(self.open_ones.values()):
            there.go.set()
            there.inbox.put((2, b""))

    def connect(self, port):
        c = Connection(self, next(self.numbers))
        self.open_ones[c.n] = c
        try:
            self.send(c.n, 0, struct.pack(">H", port))
            kind, data = c.inbox.get(timeout=20)
        except (OSError, ValueError, queue.Empty):
            kind, data = 3, b"\0"
        if kind != 3 or data != b"\1":
            self.open_ones.pop(c.n, None)
            raise ConnectionError("nothing answers on port %d" % port)
        return c


class Connection:
    def __init__(self, tunnel, n):
        self.tunnel, self.n, self.inbox, self.waiting, self.paused = tunnel, n, queue.Queue(), 0, False
        self.telling, self.go = threading.Lock(), threading.Event()
        self.go.set()

    def tell(self, kind):
        with self.telling, contextlib.suppress(OSError, ValueError):
            if self.paused == (kind == 4):
                self.tunnel.send(self.n, kind)

    def recv(self):
        """The next piece, or b"" at the end."""
        kind, data = self.inbox.get()
        self.waiting -= len(data)
        if self.paused and self.waiting < LOW:
            self.paused = False
            self.tell(5)
        if kind == 2:
            self.inbox.put((2, b""))
            return b""
        return data

    def sendall(self, data):
        for at in range(0, len(data), 1 << 16):
            self.go.wait()
            self.tunnel.send(self.n, 1, data[at:at + (1 << 16)])

    def close(self):
        if self.tunnel.open_ones.pop(self.n, None):
            try:
                self.tunnel.send(self.n, 2)
            except (OSError, ValueError):
                pass
            self.go.set()
            self.inbox.put((2, b""))


# Scripts in a page can send packets out (WebRTC), and no rule for pages stops that.
OFFLINE = "The internet is off for this chat, so its web apps don't open in your own browser, which could let something out. They work in the chat's browser: click the globe under Container, and go to http://localhost:%d."


class Apps:
    """Web apps in containers, each at an address of its own: http://<random>.localhost:<port>. Only this PC can open them."""

    def __init__(self, box, web_port):
        self.box = box
        WEB_PORT[0] = web_port
        self.first = web_port * 10 if web_port * 10 + APP_PORTS < 65536 else 11840
        self.lock, self.tunnels, self.running = threading.Lock(), {}, {}  # running: (cid, port) -> server

    def ports(self):
        return range(self.first, self.first + APP_PORTS)

    def tunnel(self, cid):
        """The chat's container has to run already: starting it would bring no app back."""
        with self.lock:
            t = self.tunnels.get(cid)
            if not t or not t.alive():
                if self.box._status(cid) != "running":
                    raise SandboxError("The container isn't running, so the app isn't either. Ask Claude to start it again.")
                t = self.tunnels[cid] = Tunnel(self.box.container(cid))
            return t

    def listening(self, cid, port):
        try:
            self.tunnel(cid).connect(port).close()
            return True
        except ConnectionError:
            return False

    def open(self, cid, port):
        if self.box.offline(cid):
            raise SandboxError(OFFLINE % port)
        if not self.listening(cid, port):
            raise SandboxError("Nothing answers on port %d in the container." % port)
        with self.lock:
            server, lost = self.running.get((cid, port)), []
            if not server and len(self.running) >= APP_PORTS:  # those whose container has stopped only take up an address
                lost = [self.running.pop(k) for k in list(self.running) if not self.tunnels.get(k[0]) or not self.tunnels[k[0]].alive()]
                for old in lost:
                    old.shutdown()
                    old.server_close()
            if not server:
                for free in self.ports():
                    if free in [s.server_address[1] for s in self.running.values()]:
                        continue
                    try:
                        server = AppServer(self, cid, port, free)
                        break
                    except OSError:
                        continue
                else:
                    raise SandboxError("%d apps are open already. Close one first." % APP_PORTS)
                threading.Thread(target=server.serve_forever, daemon=True).start()
                self.running[cid, port] = server
            return "http://%s/" % server.name

    def close(self, cid, port=None):
        with self.lock:
            gone = [self.running.pop(k) for k in list(self.running) if k[0] == cid and port in (None, k[1])]
            tunnel = self.tunnels.pop(cid, None) if port is None else None
        for server in gone:
            server.shutdown()
            server.server_close()
        if tunnel:
            tunnel.close()


class AppServer(socketserver.ThreadingTCPServer):
    daemon_threads, allow_reuse_address, request_queue_size = True, True, 64

    def __init__(self, apps, cid, port, listen):
        # A name of its own, which nobody can guess: other programs on localhost and apps of other chats share nothing with it.
        self.apps, self.cid, self.port, self.name = apps, cid, port, "%s.localhost:%d" % (secrets.token_hex(12), listen)
        super().__init__(("127.0.0.1", listen), AppHandler)

    def handle_error(self, request, address):
        pass


HEAD = 64 * 1024
WEB_PORT = [1184]  # where Qubane's own page is, which may show apps in a frame


class AppHandler(socketserver.BaseRequestHandler):
    """Passes one request on. What comes back is not trusted: its head is taken apart and written again, always with the
    rules that keep the page away from plain http addresses other than itself, such as your router's."""

    def head(self, receive, data=b""):
        """Returns (lines, what came after them). Raises ValueError when it isn't a proper head."""
        while b"\r\n\r\n" not in data:
            part = receive()
            if not part:
                raise ValueError("it ended too early")
            data += part
            if len(data) > HEAD and b"\r\n\r\n" not in data[:HEAD]:
                raise ValueError("it is too long")
        head, _, rest = data.partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        if len(head) > HEAD or any(b"\n" in line or b"\r" in line or b"\0" in line for line in lines) or any(not re.match(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+:", line) for line in lines[1:]):
            raise ValueError("it has odd lines")
        return lines, rest

    def answer(self, status, text):
        body = ("<!doctype html><meta charset=utf-8><body style='font:16px system-ui;padding:2rem'>%s" % text).encode()
        self.request.sendall(b"HTTP/1.1 %s\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: %d\r\nContent-Security-Policy: default-src 'none'; style-src 'unsafe-inline'\r\nConnection: close\r\n\r\n" % (status, len(body)) + body)

    def handle(self):
        server = self.server
        self.request.settimeout(3600)
        try:
            lines, rest = self.head(lambda: self.request.recv(65536))
        except (ValueError, OSError):
            return
        fields = {}
        for line in lines[1:]:
            name, _, value = line.partition(b":")
            fields[name.strip().lower()] = value.strip().lower()
        me, inner = server.name.encode(), b"localhost:%d" % server.port
        if fields.get(b"host") != me:  # the name is random, so knowing it is the permission
            return self.answer(b"403 Forbidden", "Only Qubane can open this app.")
        if b"service-worker" in fields:  # it could answer without the rules, and stay after the chat is gone
            return self.answer(b"403 Forbidden", "Service workers don't work here.")
        if server.apps.box.offline(server.cid):
            return self.answer(b"403 Forbidden", OFFLINE % server.port)
        upgrade = b"upgrade" in fields.get(b"connection", b"")
        try:
            there = server.apps.tunnel(server.cid).connect(server.port)
        except (ConnectionError, SandboxError):
            return self.answer(b"502 Bad Gateway", "The app in the container doesn't answer. It may have been stopped, or it's still starting. Reload to try again.")
        try:
            there.sendall(b"\r\n".join(self.to_app(lines, me, inner, upgrade)) + b"\r\n\r\n" + rest)
            threading.Thread(target=self.upstream, args=(there,), daemon=True).start()
            rest = b""
            while True:
                lines, rest = self.head(there.recv, rest)
                status = re.fullmatch(rb"HTTP/1\.[01] ([1-5]\d\d)(?: .*)?", lines[0])
                if not status:
                    raise ValueError("no status")
                if status.group(1)[:1] != b"1" or status.group(1) == b"101" and upgrade:
                    break  # others only announce the real one
            self.request.sendall(b"\r\n".join(self.from_app(lines, me, inner, status.group(1) == b"101")) + b"\r\n\r\n" + rest)
            while data := there.recv():
                self.request.sendall(data)
        except ValueError as e:
            with contextlib.suppress(OSError):
                self.answer(b"502 Bad Gateway", "The app gave an answer that can't be passed on: %s." % e)
        except OSError:
            pass
        finally:
            there.close()
            with contextlib.suppress(OSError):
                self.request.shutdown(socket.SHUT_RDWR)

    @staticmethod
    def to_app(lines, me, inner, upgrade):
        """The app sees requests to its own localhost, because many development servers refuse other names."""
        out = lines[:1]
        for line in lines[1:]:
            name = line.partition(b":")[0].strip().lower()
            if name == b"host":
                line = b"Host: " + inner
            elif name in (b"origin", b"referer"):
                line = line.replace(b"http://" + me, b"http://" + inner)
            elif name in (b"connection", b"keep-alive") and not upgrade:
                continue
            out.append(line)
        return out + ([] if upgrade else [b"Connection: close"])

    @staticmethod
    def from_app(lines, me, inner, upgraded):
        if upgraded:
            return lines
        out, whole = lines[:1], []
        for line in lines[1:]:
            if line[:1] in b" \t" and whole:  # an old way to go on in the next line
                whole[-1] += b" " + line.strip()
            else:
                whole.append(line)
        for line in whole:
            name, _, value = line.partition(b":")
            name, value = name.strip().lower(), value.strip()
            if name in (b"x-frame-options", b"connection", b"keep-alive", b"clear-site-data", b"content-security-policy-report-only", b"report-to", b"reporting-endpoints", b"nel", b"connection-allowlist-report-only"):
                continue
            if name == b"content-security-policy":  # without the addresses that reports go to, which could be anywhere in your home network
                line = b"Content-Security-Policy: " + b",".join(b";".join(p for p in policy.split(b";") if p.split()[:1] and p.split()[0].lower() not in (b"report-uri", b"report-to")) for policy in value.split(b","))
            if name == b"location":
                line = b"Location: " + re.sub(rb"^http://(localhost|127\.0\.0\.1|\[::1\]):%s(?=/|$)" % inner.split(b":")[1], b"http://" + me, value)
            elif name == b"set-cookie":  # in Qubane's panel the app is a page of another site, and gets its cookies only like this
                parts = [p.strip() for p in value.split(b";")]
                line = b"Set-Cookie: " + b"; ".join([p for p in parts if p.lower().split(b"=")[0] not in (b"samesite", b"secure", b"partitioned", b"domain") or p is parts[0]] + [b"SameSite=None", b"Secure", b"Partitioned"])
            out.append(line)
        return out + [b"Connection: close", b'Connection-Allowlist: (response-origin "https://*:*/*" "wss://*:*/*"); redirects=allow', b"Content-Security-Policy: default-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob: https: wss: ws://%s; form-action 'self'; "
                      b"frame-ancestors 'self' http://localhost:%d http://127.0.0.1:%d" % (me, WEB_PORT[0], WEB_PORT[0])]

    def upstream(self, there):
        try:
            while data := self.request.recv(65536):
                there.sendall(data)
        except (OSError, ValueError):
            pass
        there.close()


KINDS = {"pdf": "pdf", "html": "html", "htm": "html", "svg": "image", "png": "image", "jpg": "image", "jpeg": "image", "gif": "image", "webp": "image", "mmd": "mermaid", "mermaid": "mermaid",
         "dot": "dot", "gv": "dot", "csv": "table", "tsv": "table", "md": "markdown", "markdown": "markdown"}


def kind_of(path):
    return KINDS.get(posixpath.basename(path).rpartition(".")[2].lower(), "text")


__all__ = ["Apps", "Previews", "kind_of"]
