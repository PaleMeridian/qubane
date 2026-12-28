"""The proxy for web apps, with a stand-in for the connection into the container."""

import contextlib
import hashlib
import itertools
import socket
import subprocess
import sys
import threading
import time
import types
import unittest

from qubane import inside, preview


class Pipe:
    def __init__(self, replies):
        self.replies, self.sent = list(replies), b""

    def sendall(self, data):
        self.sent += data

    def recv(self):
        return self.replies.pop(0) if self.replies else b""

    def close(self):
        pass


class Proxy(unittest.TestCase):
    offline = False

    def ask(self, *replies, request="GET / HTTP/1.1\r\nHost: {me}\r\nCookie: a=b\r\nOrigin: http://{me}\r\n\r\n"):
        pipe = Pipe(replies)
        apps = types.SimpleNamespace(tunnel=lambda cid: types.SimpleNamespace(connect=lambda port: pipe), box=types.SimpleNamespace(offline=lambda cid: self.offline))
        server = preview.AppServer(apps, "abc123", 5173, 0)
        server.name = server.name.rpartition(":")[0] + ":%d" % server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with socket.create_connection(server.server_address, 5) as s:
                s.sendall(request.format(me=server.name).encode())
                s.shutdown(socket.SHUT_WR)
                got = b""
                while data := s.recv(65536):
                    got += data
        finally:
            server.shutdown()
            server.server_close()
        self.me = server.name
        return got, pipe.sent

    def test_the_rules_are_always_there(self):
        good = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nX-Frame-Options: DENY\r\n\r\nhello"
        for reply in ([good], [b"HTTP/1.1 100 Continue\r\n\r\n", good], [b"HTTP/1.1 103 Early Hints\r\nLink: </a>\r\n\r\n" + good], [good[:30], good[30:]]):
            got, sent = self.ask(*reply)
            head, _, body = got.partition(b"\r\n\r\n")
            self.assertTrue(head.startswith(b"HTTP/1.1 200") and body == b"hello" and head.count(b"Content-Security-Policy: default-src 'self'") == 1 and b"X-Frame" not in head, got)
        self.assertIn(b"Host: localhost:5173\r\n", sent)
        self.assertIn(b"Origin: http://localhost:5173\r\n", sent)
        for bad in (b"HTTP/1.1 200 OK\nContent-Type: text/html\n\nhello\r\n\r\n", b"HTTP/1.1 200 OK\r\nA: b\nC: d\r\n\r\nx", b"HTTP/1.1 200 OK\r\nA: " + b"x" * 70000 + b"\r\n\r\nx", b"<h1>no head</h1>",
                    b"HTTP/1.1 200 OK\r\n folded: x\r\n\r\nx", b"HTTP/1.1 101 Switching\r\n\r\n<h1>x", b"HTTP/0.9 200 OK\r\n\r\nx"):
            got, _ = self.ask(bad)
            self.assertTrue(got.startswith(b"HTTP/1.1 502 ") and b"default-src 'none'" in got, got[:200])

    def test_names_cookies_and_redirects(self):
        got, _ = self.ask(b"HTTP/1.1 302 Found\r\nLocation: http://localhost:5173/next\r\nSet-Cookie: s=1; Path=/; SameSite=Lax; Domain=localhost; HttpOnly\r\n\r\n")
        self.assertIn(b"Location: http://%s/next\r\n" % self.me.encode(), got)
        self.assertIn(b"Set-Cookie: s=1; Path=/; HttpOnly; SameSite=None; Secure; Partitioned\r\n", got)
        got, _ = self.ask(b"HTTP/1.1 302 Found\r\nLocation: http://localhost:51739/next\r\n\r\n")
        self.assertIn(b"http://localhost:51739/next", got)
        got, _ = self.ask(b"HTTP/1.1 200 OK\r\nContent-Security-Policy: img-src 'self'; report-uri http://192.168.0.1/a, script-src 'self',report-to x\r\nReport-To: {}\r\n"
                          b"Content-Security-Policy-Report-Only: default-src 'none'; report-uri http://192.168.0.1/b\r\n\r\nx")  # reports could go to anything in your home network
        self.assertTrue(b"192.168" not in got and b"eport" not in got and b"img-src 'self'" in got and b"script-src 'self'" in got and b"Connection-Allowlist: " in got, got)
        self.offline = True  # no internet: then nothing of it runs in your browser
        got, sent = self.ask(b"HTTP/1.1 200 OK\r\n\r\nsecret")
        self.assertTrue(got.startswith(b"HTTP/1.1 403") and b"secret" not in got and not sent, got)
        self.offline = False
        for request in ("GET / HTTP/1.1\r\nHost: localhost:11840\r\n\r\n", "GET /sw.js HTTP/1.1\r\nHost: {me}\r\nService-Worker: script\r\n\r\n"):
            self.assertTrue(self.ask(b"HTTP/1.1 200 OK\r\n\r\nx", request=request)[0].startswith(b"HTTP/1.1 403"))
        got, sent = self.ask(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n\x81\x02hi", request="GET /ws HTTP/1.1\r\nHost: {me}\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n")
        self.assertTrue(got.endswith(b"\x81\x02hi") and b"Upgrade: websocket" in sent and b"Connection: Upgrade" in sent)


class Here(preview.Tunnel):
    """The real relay, but in this computer and not in a container."""

    def __init__(self):
        self.proc = subprocess.Popen([sys.executable, "-I", "-c", inside.RELAY], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.numbers, self.lock, self.open_ones = itertools.count(1), threading.Lock(), {}
        threading.Thread(target=self._read, daemon=True).start()

    def close(self):
        super().close()
        self.proc.stdout.close()
        with contextlib.suppress(OSError):
            self.proc.stdin.close()


class Relay(unittest.TestCase):
    def setUp(self):
        self.tunnel = Here()
        self.addCleanup(self.tunnel.close)

    def app(self, answer):
        """A program that gives each connection to answer. Returns its port."""
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def serve():
            while True:
                try:
                    connection = server.accept()[0]
                except OSError:
                    return
                threading.Thread(target=self.one, args=(answer, connection), daemon=True).start()
        threading.Thread(target=serve, daemon=True).start()
        return server.getsockname()[1]

    @staticmethod
    def one(answer, connection):
        with connection:
            answer(connection)

    def everything(self, connection):
        got = b""
        while data := connection.recv():
            got += data
        return got

    def test_an_app_that_is_slow_to_read_an_upload(self):
        go, block, count = threading.Event(), bytes(range(256)) * 4096, 230

        def busy(s):
            go.wait(30)
            seen, left = hashlib.sha1(), count << 20
            while left and (data := s.recv(1 << 20)):
                seen.update(data)
                left -= len(data)
            s.sendall(seen.hexdigest().encode())
        upload = self.tunnel.connect(self.app(busy))
        sender = threading.Thread(target=lambda: [upload.sendall(block) for _ in range(count)], daemon=True)
        sender.start()
        sender.join(0.5)
        answers = []
        other = threading.Thread(target=lambda: answers.append(self.everything(self.tunnel.connect(self.app(lambda s: s.sendall(b"hello"))))), daemon=True)
        other.start()
        other.join(5)
        held = sender.is_alive()  # the upload waits outside, and doesn't fill the container's memory
        go.set()
        self.assertEqual((answers, held), ([b"hello"], True))
        want = hashlib.sha1()
        for _ in range(count):
            want.update(block)
        self.assertEqual(self.everything(upload), want.hexdigest().encode())

    def test_what_was_sent_last_arrives(self):
        got, all_there = [], threading.Event()

        def whole(s):
            size = 0
            while data := s.recv(65536):
                size += len(data)
            got.append(size)
            if len(got) == 20:
                all_there.set()
        port = self.app(whole)
        for _ in range(20):
            connection = self.tunnel.connect(port)
            connection.sendall(b"x" * 300000)
            connection.close()
        self.assertTrue(all_there.wait(10))
        self.assertEqual(set(got), {300000})

    def test_an_upload_that_is_refused_or_cancelled(self):
        def refuse(s):
            s.recv(10)
            s.sendall(b"too large")
            time.sleep(0.2)  # or its answer is lost with what it didn't read
        upload = self.tunnel.connect(self.app(refuse))
        sender = threading.Thread(target=upload.sendall, args=(b"x" * (30 << 20),), daemon=True)
        sender.start()
        self.assertEqual(upload.recv(), b"too large")
        sender.join(10)
        self.assertFalse(sender.is_alive())
        go = threading.Event()
        self.addCleanup(go.set)
        upload = self.tunnel.connect(self.app(lambda s: go.wait(30)))  # it never reads
        sender = threading.Thread(target=upload.sendall, args=(b"x" * (30 << 20),), daemon=True)
        sender.start()
        sender.join(0.5)
        upload.close()
        sender.join(10)
        self.assertFalse(sender.is_alive())


class Pages(unittest.TestCase):
    def test_no_scripts_without_internet(self):
        offline = set()
        p = preview.Previews(types.SimpleNamespace(offline=lambda cid: cid in offline), "/nothing", "/nothing")
        rules = lambda url: p.get(*url[9:].split("/"), "localhost:1184")[1]["Content-Security-Policy"]
        url = p.page("abc123", text="<script>1</script>", libraries=True)
        self.assertTrue("allow-scripts" in rules(url) and "https://" in rules(url))
        offline.add("abc123")  # also for a page that is open already, when it's loaded again
        ahead = "<!doctype html><LINK rel='pre&#114;ender' href='http://192.168.0.1/'><link rel=stylesheet href=a.css><p>x"
        for data in (ahead, "\ufeff" + ahead):
            data = p.get(*p.page("abc123", text=data)[9:].split("/"), "localhost:1184")
            self.assertEqual((data[0].decode().count("<link"), data[0].decode().count("<LINK"), data[1]["Connection-Allowlist"]), (1, 0, "(response-origin)"))
        self.assertNotIn(b"<link", preview.without_prerender(ahead.encode("utf-16")).lower().replace(b"<link rel=stylesheet", b""))
        self.assertTrue(rules(url).startswith("sandbox; default-src 'none'") and "script" not in rules(url) and "https:" not in rules(url), rules(url))


if __name__ == "__main__":
    unittest.main()
