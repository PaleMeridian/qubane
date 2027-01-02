"""The page on which you sign in to a company's service, for the stand-ins of its program: a real page with Allow and Deny.
What it answers goes to the address in the request, as OAuth wants it, or it shows a code to copy."""

import html
import secrets
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>%s</title>
<style>body{font:16px system-ui;display:grid;place-items:center;min-height:90vh;margin:0;background:#f4f4f2;color:#222}main{background:#fff;border:1px solid #ddd;border-radius:12px;padding:28px 32px;max-width:26rem}
button{font:inherit;padding:8px 18px;border-radius:8px;border:1px solid #999;background:#fff;cursor:pointer}button.main{background:#222;color:#fff}small{color:#666}code{user-select:all;background:#eee;padding:4px 6px;overflow-wrap:anywhere}</style>
<main>%s<p><small>A stand-in for tests. Nothing here goes to a real service.</small></p></main></html>"""


class SignInPage:
    def __init__(self, port=0, name="Claude", email="me@example.com"):
        self.name, self.email, self.codes, self.seen = name, email, {}, []
        page = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def show(self, text, status=200):
                raw = (PAGE % (page.name, text)).encode()
                self.send_response(status)
                self.send_header("content-type", "text/html; charset=utf-8")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                path, _, query = self.path.partition("?")
                q = dict(urllib.parse.parse_qsl(query))
                page.seen.append(self.path)
                if path == "/success":
                    return self.show("<h1>You're signed in</h1><p>You can close this page.</p>")
                if path == "/failed":
                    return self.show("<h1>You weren't signed in</h1><p>You can close this page.</p>")
                back = urllib.parse.urlsplit(q.get("redirect_uri", ""))
                if back.scheme != "http" or back.hostname not in ("localhost", "127.0.0.1"):
                    return self.show("<h1>Error</h1><p>Invalid request: redirect_uri</p>", 400)
                answer = q.pop("answer", None)
                if answer in ("allow", "code"):
                    code = page.give(q.get("state", ""))
                    if answer == "code":
                        return self.show("<h1>Your code</h1><p>Paste this into %s:</p><p><code>%s</code></p>" % (html.escape(page.name), html.escape(code + "#" + q.get("state", ""))))
                    return self.go(q["redirect_uri"], code=code, state=q.get("state", ""))
                if answer == "deny":
                    return self.go(q["redirect_uri"], error="access_denied", state=q.get("state", ""))
                fields = "".join('<input type="hidden" name="%s" value="%s">' % (html.escape(k), html.escape(v)) for k, v in q.items())
                self.show('<h1>%s</h1><p>Allow this program to use your account <strong>%s</strong>?</p><form action="%s">%s<p><button class="main" name="answer" value="allow">Allow</button> '
                          '<button name="answer" value="deny">Deny</button> <button name="answer" value="code">Show a code</button></p></form>' % (html.escape(page.name), html.escape(page.email), html.escape(path), fields))

            def go(self, there, **values):
                self.send_response(302)
                self.send_header("location", there + ("&" if "?" in there else "?") + urllib.parse.urlencode(values))
                self.send_header("content-length", "0")
                self.end_headers()
        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def give(self, state):
        code = secrets.token_urlsafe(24)
        self.codes[code] = state
        return code

    def redeem(self, code, state):
        """A code counts once, and only for the sign-in that it was made for."""
        return self.codes.pop(code, None) == state

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Waiting:
    """The program's own small server, to which that page sends you back. Where it's in a container, nobody can see its port."""

    def __init__(self, page):
        self.got, self.there = None, threading.Event()
        waiting = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                path, _, query = self.path.partition("?")
                q = dict(urllib.parse.parse_qsl(query))
                if "code" not in q and "error" not in q:  # such as an icon
                    return self.send_error(404)
                self.send_response(302)
                self.send_header("location", page.url + ("/success" if "code" in q else "/failed"))
                self.send_header("content-length", "0")
                self.end_headers()
                waiting.got = q
                waiting.there.set()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def free_port():
    import socket
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]
