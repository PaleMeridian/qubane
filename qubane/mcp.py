"""MCP servers: tools from elsewhere, such as GitHub, a calendar or a database, for the chats you choose.

An online server is reached by Qubane itself, so its sign-in never gets into a container. A server that is a program runs
in the container of each chat that uses it, with what that chat can reach and nothing else.

Both ways of speaking are understood: the one since 2026-07-28, where each request stands for itself, and the older one,
which begins with "initialize". The old transport with two addresses (SSE) isn't."""

import base64
import contextlib
import hashlib
import http.client
import json
import logging
import os
import queue
import re
import secrets
import shlex
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import windows
from .llm import too_large
from .sandbox import PROGRAMS, SECCOMP, SandboxError

log = logging.getLogger("qubane")
NEW, OLD = "2026-07-28", "2025-11-25"
SPOKEN = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")  # older versions that work the same way for what is used here
ME = {"name": "Qubane", "version": "1"}
META = "io.modelcontextprotocol/"
MOST = 20 << 20                      # bytes of one answer
CALL, HELLO = 300, 120               # seconds for a call, and for a program to start, which may first download itself
TOOLS = 400                          # tools of one server that are looked at
UNKNOWN = ("invalid_client", "unauthorized_client")  # what a sign-in service says to a program that it doesn't know (any more)
TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
SECRET = re.compile(r"key(?!board|word)|token(?!i)|secret|pass(?!age|ive)|pwd|credential|cookie|signature|session|webhook|connection.?string|auth(?!or(?!iz))|(?<![a-z])(pat|pin|pw|otp|dsn|login)(?![a-z])", re.I)  # names of headers and variables whose value is one
WORD = re.compile(r"[A-Z]?[a-z]{1,15}|[A-Z]{1,15}|\d{1,12}|[A-Za-z0-9]{1,3}")
PLACE = re.compile(r"(?:https?:/|~|\.{0,2}|[A-Za-z]:)[\\/][\w\\/ .:-]*|[\w.+-]+@[\w-]+(?:\.[\w-]+)+")  # an address without a user, a path or an email address
NAME = re.compile(r"(?=.{1,20}\Z)(?:[A-Z]?[a-z]+){1,4}\d{0,4}")  # a part of one, such as myProject2


class Wrong(SandboxError):
    """A server that didn't do what was asked. The text is for people."""


class SignIn(Wrong):
    """It wants to know who you are. challenge: what it said about that. more: it knows, but you haven't allowed enough for this."""

    def __init__(self, challenge="", more=False):
        super().__init__("This needs more access than you allowed. Sign in again in Settings under MCP servers. What worked before still works." if more else "You have to sign in first, in Settings under MCP servers.")
        self.challenge, self.more = challenge, more


class Outdated(Wrong):
    """The server didn't do it, because the tool isn't as it was when it was asked for its tools."""


class Answered(Exception):
    """An error that the server gave in its own protocol."""

    def __init__(self, error):
        self.code, self.data = error.get("code"), error.get("data")
        super().__init__(" ".join(str(error.get("message") or "no reason given").split())[:1000])


def is_secret(name, value):
    """Everything is one, unless it's plainly something else: words, numbers and lists of them, addresses and paths. Those also stand in
    texts, such as "issues" for the tools that you want. But not when the name says that it's a secret."""
    if SECRET.search(name) and not (value.isdigit() and "tokens" in name.lower()) or re.match(r"(?i)(bearer|basic|token) ", value):
        return True
    value = re.sub(r"[^\W\d_a-zA-Z]", "a", value)  # letters like ü are letters too
    parts = lambda signs: [p for p in re.split(signs, value) if p]
    return not (all(WORD.fullmatch(p) for p in parts(r"[\s.,;_/-]+")) or PLACE.fullmatch(value) and all(WORD.fullmatch(p) or NAME.fullmatch(p) for p in parts(r"[\s.:@+~_\\/-]+")))


# ------------------------------------------------------------------------- the web


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):  # a token must not follow to another place
        return None


class Here(urllib.request.HTTPHandler):
    """Also reaches programs that only listen on Windows' localhost."""

    def http_open(self, request):
        return self.do_open(windows.Connection, request)


web = urllib.request.build_opener(NoRedirects, Here)


def is_near(url):
    return (urllib.parse.urlsplit(url).hostname or "") in ("localhost", "127.0.0.1", "::1")


def address(url, what="The address", near=True):
    """near: may it be a program on this PC? Not when a server from elsewhere names it."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or re.search(r"[\s\x00-\x1f]", url):
        raise Wrong("%s must look like https://example.com/mcp." % what)
    if is_near(url) and not near:
        raise Wrong("%s leads to this PC, which a server from elsewhere can't ask for." % what)
    if parts.scheme == "http" and not is_near(url):
        raise Wrong("%s must begin with https://, or anyone on the way could read along." % what)
    return urllib.parse.urlunsplit(parts._replace(fragment=""))


def fetch(url, data=None, headers=None, timeout=30):
    """Returns (status, headers, body), also for errors."""
    try:
        r = web.open(urllib.request.Request(url, data, dict({"User-Agent": "Qubane"}, **(headers or {}))), timeout=timeout)
    except urllib.error.HTTPError as e:
        r = e
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise Wrong("%s can't be reached: %s." % (urllib.parse.urlsplit(url).hostname, getattr(e, "reason", None) or e))
    with r:
        try:
            return r.status, r.headers, r.read(1 << 20)
        except (OSError, http.client.HTTPException) as e:
            raise Wrong("%s broke off: %s." % (urllib.parse.urlsplit(url).hostname, e))


def document(url, near=False):
    """A JSON object from an address, or None."""
    with contextlib.suppress(Wrong, ValueError, RecursionError):
        status, _, body = fetch(address(url, near=near), headers={"Accept": "application/json"})
        found = json.loads(body) if status == 200 else None
        return found if isinstance(found, dict) else None
    return None


def read_json(raw):
    """JSON from outside. Half characters, such as a cut-off emoji, could not be sent on to the model."""
    try:
        return json.loads(json.dumps(json.loads(raw), ensure_ascii=False).encode("utf-16", "surrogatepass").decode("utf-16", "replace"))
    except RecursionError:
        raise ValueError("nested too deeply")


@contextlib.contextmanager
def at_most(r, seconds):
    """However slowly an answer trickles in: after this time the connection is cut. Gives an event that tells whether it was."""
    late = threading.Event()

    def cut():
        late.set()
        inner = r
        for name in ("fp", "fp", "raw", "_sock"):  # an error wraps the answer once more
            inner = getattr(inner, name, inner)
        with contextlib.suppress(OSError, AttributeError):
            inner.shutdown(socket.SHUT_RDWR)
    clock = threading.Timer(seconds, cut)
    clock.daemon = True
    clock.start()
    try:
        yield late
    finally:
        clock.cancel()


def events(stream):
    """The messages of a text/event-stream."""
    data, size = [], 0
    while line := stream.readline(MOST):
        size += len(line)
        if size > MOST:
            raise Wrong("The answer is too large.")
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            data.append(line[5:].removeprefix(b" "))
        elif not line and data:
            with contextlib.suppress(ValueError):
                yield read_json(b"\n".join(data))
            data = []
    if data:
        with contextlib.suppress(ValueError):
            yield read_json(b"\n".join(data))


def in_header(value):
    """A value as it may stand in a header."""
    text = str(value).lower() if isinstance(value, bool) else str(value)
    plain = re.fullmatch(r"[\x21-\x7e]([\x20-\x7e]*[\x21-\x7e])?", text) and not (text.startswith("=?base64?") and text.endswith("?="))
    return text if plain else "=?base64?%s?=" % base64.b64encode(text.encode("utf-8", "replace")).decode()


def mirrored(schema, path=()):
    """Inputs that the server also wants to see in a header: [(path, name)]. Raises ValueError when that isn't as it should be."""
    out, inner = [], schema.get("properties") if isinstance(schema, dict) else None
    for key, rule in (inner or {}).items() if isinstance(inner, dict) else ():
        if isinstance(rule, dict):
            name = rule.get("x-mcp-header")
            if name is not None:
                if not isinstance(name, str) or not TOKEN.fullmatch(name) or rule.get("type") not in ("string", "integer", "boolean"):
                    raise ValueError
                out.append((path + (key,), name))
            out += mirrored(rule, path + (key,))
    if not path and (len({n.lower() for _, n in out}) < len(out) or json.dumps(schema).count('"x-mcp-header"') > len(out)):
        raise ValueError
    return out


# ------------------------------------------------------------------------- speaking to one server


class Speaker:
    """What both kinds have in common. send(method, params, timeout) gives the result, or raises."""
    old = None      # the version of an older server, once that is known
    session = None

    def __init__(self):
        self.count, self.lock = 0, threading.RLock()

    def number(self):
        with self.lock:
            self.count += 1
            return self.count

    def filled(self, params):
        if self.old:
            return params
        return dict(params, _meta={META + "protocolVersion": NEW, META + "clientInfo": ME, META + "clientCapabilities": {}})

    HELLO = {"protocolVersion": OLD, "capabilities": {}, "clientInfo": ME}

    def welcomed(self, result):
        version = result.get("protocolVersion")
        if version not in SPOKEN:
            raise Wrong("It speaks a version of MCP that Qubane doesn't know: %s." % str(version)[:40])
        self.old = version

    @staticmethod
    def asked(m):
        """The answer when a server asks something itself, or None when it doesn't. Only "are you there" has one."""
        if isinstance(m, dict) and "method" in m and "id" in m:
            return {"jsonrpc": "2.0", "id": m["id"], **({"result": {}} if m["method"] == "ping" else {"error": {"code": -32601, "message": "not supported"}})}

    def tools(self):
        """[{"name", "about", "input", "reads"}]"""
        out, cursor = [], None
        for _ in range(50):  # pages
            r = self.send("tools/list", {"cursor": cursor} if cursor else {}, 60)
            for t in r.get("tools") or ():
                if not isinstance(t, dict) or not isinstance(t.get("name"), str) or not re.fullmatch(r"[^\s\x00-\x1f]{1,200}", t["name"]):
                    continue
                schema, notes = t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else {"type": "object"}, t.get("annotations")
                try:
                    mirrored(schema)
                except ValueError:
                    log.warning("an MCP tool was left out, because its x-mcp-header isn't valid: %s", t["name"])
                    continue
                out.append({"name": t["name"], "about": str(t.get("description") or t.get("title") or "")[:20000], "input": schema, "reads": bool(isinstance(notes, dict) and notes.get("readOnlyHint") is True)})
            cursor = r.get("nextCursor")
            if not cursor or len(out) >= TOOLS:
                break
        return out[:TOOLS]

    def call(self, tool, given):
        r = self.send("tools/call", {"name": tool["name"], "arguments": given}, CALL, tool)
        if r.get("resultType") == "input_required":
            raise Wrong("It asks for more before it goes on, which Qubane can't show yet: %s" % "; ".join(
                str(q.get("params", {}).get("message", q.get("method")))[:300] for q in (r.get("inputRequests") or {}).values() if isinstance(q, dict)))
        return r


class Online(Speaker):
    def __init__(self, url, headers):
        super().__init__()
        self.url, self.headers = url, headers

    def post(self, body, timeout, more):
        """Returns the result, or None for a message that gets no answer."""
        data, host = json.dumps(body).encode(), urllib.parse.urlsplit(self.url).hostname
        lost = " The call may have been carried out all the same." if body.get("method") == "tools/call" else ""
        headers = dict({"User-Agent": "Qubane", "Content-Type": "application/json", "Accept": "application/json, text/event-stream"}, **self.headers(), **more)
        try:
            r = web.open(urllib.request.Request(self.url, data, headers), timeout=timeout)
        except urllib.error.HTTPError as e:
            r = e
        except TimeoutError:  # it took the request. Without a connection it's a URLError
            raise Wrong("%s didn't answer within %d seconds.%s" % (host, timeout, lost))
        except (OSError, ValueError, http.client.HTTPException) as e:
            raise Wrong("%s can't be reached: %s." % (host, getattr(e, "reason", None) or e))
        with r, at_most(r, timeout) as late:
            if r.status == 401 or r.status == 403 and "insufficient_scope" in (r.headers.get("WWW-Authenticate") or ""):
                raise SignIn(r.headers.get("WWW-Authenticate") or "Bearer", more=r.status == 403 and "Authorization" in headers)
            if self.old and r.headers.get("Mcp-Session-Id"):
                self.session = r.headers["Mcp-Session-Id"]
            if "id" not in body or "method" not in body:
                return None
            found = None
            try:
                if r.headers.get_content_type() == "text/event-stream":
                    for m in events(r):
                        if self.old and self.asked(m):  # an older server may wait for this before it goes on
                            with contextlib.suppress(Wrong):
                                self.post(self.asked(m), 10, self.since())
                        elif isinstance(m, dict) and m.get("id") == body["id"] and ("result" in m or "error" in m):
                            found = m
                            break
                else:
                    raw = r.read(MOST + 1)
                    if len(raw) > MOST:
                        raise Wrong("The answer is too large.")
                    if r.length:  # reading up to a limit doesn't tell when something is missing
                        raise http.client.IncompleteRead(raw, r.length)
                    found = read_json(raw or b"null")
            except (OSError, http.client.HTTPException) as e:
                if not late.is_set():
                    raise Wrong("It broke off in the middle of its answer: %s.%s" % (e, lost))
            except ValueError:
                pass
            if found is None and late.is_set():
                raise Wrong("It didn't finish its answer within %d seconds.%s" % (timeout, lost))
            if r.status == 404 and self.session:  # it has forgotten this session. Most servers also say that as an error of their protocol
                raise Refused(404)
            if isinstance(found, dict) and isinstance(found.get("error"), dict):
                raise Answered(found["error"])
            if r.status in (301, 302, 303, 307, 308):
                raise Wrong("That address leads to another one: %s" % str(r.headers.get("Location"))[:300])
            if r.status >= 400:
                raise Refused(r.status)
            if found is None and lost and r.headers.get_content_type() == "text/event-stream":  # some end it early on purpose, and want to be asked for the rest
                raise Wrong("The connection ended before the result came." + lost)
            if not isinstance(found, dict) or not isinstance(found.get("result"), dict):
                raise Wrong("It gave an answer that isn't MCP. Is this the right address?")
            return found["result"]

    def begin(self):
        """Find out which way it speaks."""
        with self.lock:
            self.old = self.session = None
            try:
                r = self.new("server/discover", {}, 30)
                if NEW not in (r.get("supportedVersions") or [NEW]):
                    raise Wrong("It speaks a version of MCP that Qubane doesn't know: %s." % ", ".join(map(str, r["supportedVersions"]))[:100])
                return
            except Answered as e:
                known = isinstance(e.data, dict) and e.data.get("supported")
                if e.code in (-32020, -32021) or e.code == -32022 and not set(known or ()) & set(SPOKEN):
                    raise Wrong("It speaks a version of MCP that Qubane doesn't know.")
            except (Refused, Wrong) as e:
                if isinstance(e, SignIn) or isinstance(e, Wrong) and re.search("can't be reached|didn't answer", str(e)):
                    raise
            try:
                self.old = OLD
                self.welcomed(self.post({"jsonrpc": "2.0", "id": self.number(), "method": "initialize", "params": self.HELLO}, 30, {}))
                self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}, 30, self.since())
            except (Refused, Wrong, Answered) as e:
                self.old = None
                if isinstance(e, Refused) and (e.status >= 500 and e.status != 501 or e.status in (408, 429)):  # 501: a web server that doesn't take POST
                    raise Wrong("It answered with status %d, so it's probably down or busy. Try again later." % e.status)
                if isinstance(e, Refused):
                    raise Wrong("It doesn't answer as an MCP server (status %d). Such an address often ends in /mcp. The older kind that ends in /sse doesn't work here." % e.status)
                raise e if isinstance(e, Wrong) else Wrong("It said: %s" % e)

    def since(self):
        return dict({"MCP-Protocol-Version": self.old} if self.old != "2025-03-26" else {}, **({"Mcp-Session-Id": self.session} if self.session else {}))

    def new(self, method, params, timeout, tool=None):
        more = {"MCP-Protocol-Version": NEW, "Mcp-Method": method}
        if method == "tools/call":
            more["Mcp-Name"] = in_header(params["name"])
            for path, name in mirrored(tool["input"]):
                value = params["arguments"]
                for key in path:
                    value = value.get(key) if isinstance(value, dict) else None
                if value is not None:
                    more["Mcp-Param-" + name] = in_header(value)
        return self.post({"jsonrpc": "2.0", "id": self.number(), "method": method, "params": self.filled(params)}, timeout, more)

    def send(self, method, params, timeout, tool=None):
        for again in (False, True):
            try:
                if not self.old:
                    return self.new(method, params, timeout, tool)
                return self.post({"jsonrpc": "2.0", "id": self.number(), "method": method, "params": params}, timeout, self.since())
            except Refused as e:
                if self.old and self.session and e.status == 404 and not again:  # it has forgotten this session
                    self.begin()
                    continue
                raise Wrong("It answered with status %d." % e.status)
            except Answered as e:
                raise (Outdated if tool and e.code == -32020 else Wrong)("It said: %s" % e)

    def close(self):
        pass


class Refused(Exception):
    def __init__(self, status):
        self.status = status


class Program(Speaker):
    """A server that is a program, spoken to over its input and output. command: what starts it, up to "docker exec"."""

    def __init__(self, command, secrets_, stop):
        super().__init__()
        self.command, self.secrets, self.stop = command, secrets_, stop
        self._start()

    def _start(self):
        self.waiting, self.errors, self.gone, self.heard = {}, "", False, False
        # Docker takes these values from its own surroundings, so they don't stand in the list of running programs.
        self.proc = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=dict(os.environ, **self.secrets))
        self.letters = queue.SimpleQueue()  # written by a thread of its own: a program that doesn't read would hold up everything else
        self.work = [threading.Thread(target=work, daemon=True) for work in (self._read, self._complain, self._send)]
        for w in self.work:
            w.start()

    def _start_again(self):
        """Programs made with the Rust SDK before 3.0 end when they get anything but the old greeting first. Did this one? Then
        it's started once more. One that ended for a reason of its own says that instead, and isn't."""
        self.letters.put(None)
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.proc.wait(10)  # a trial's container has to be gone, because the next one has the same name
        for w in self.work:
            w.join(5)
        if self.heard or self.proc.poll() is None or any(w.is_alive() for w in self.work) or self.errors.strip() and not re.search("initiali[sz]e|server/discover", self.errors, re.I):
            return False
        self._start()
        return True

    def alive(self):
        return not self.gone and self.proc.poll() is None

    def _send(self):
        with contextlib.suppress(OSError, ValueError):
            while (letter := self.letters.get()) is not None:
                self.proc.stdin.write(letter)
                self.proc.stdin.flush()
        with contextlib.suppress(OSError, ValueError):
            self.proc.stdin.close()

    def _complain(self):
        while data := self.proc.stderr.read1(4096):
            self.errors = (self.errors + data.decode("utf-8", "replace"))[-4000:]

    def _read(self):
        with contextlib.suppress(OSError, ValueError):
            while line := self.proc.stdout.readline(MOST):
                if not line.endswith(b"\n") and len(line) >= MOST:
                    break
                with contextlib.suppress(Exception):  # whatever it says, the next line may be fine
                    m = read_json(line)
                    if self.asked(m):
                        self._write(self.asked(m))
                    elif isinstance(m, dict) and ("result" in m or "error" in m):
                        self.heard = True
                        with self.lock:
                            place = self.waiting.pop(m.get("id"), None)
                        if place:
                            place[1] = m
                            place[0].set()
        self.gone = True
        with self.lock:
            for place in self.waiting.values():
                place[0].set()
            self.waiting.clear()

    def _write(self, message):
        self.letters.put(json.dumps(message).encode() + b"\n")

    def ask(self, method, params):
        n, place = self.number(), [threading.Event(), None]
        with self.lock:
            self.waiting[n] = place
        self._write({"jsonrpc": "2.0", "id": n, "method": method, "params": params})
        return n, place

    def result(self, n, place, timeout):
        if not place[0].wait(timeout) and self.alive():
            with self.lock:
                self.waiting.pop(n, None)
            self._write({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": n}})
            raise Wrong("It didn't answer within %d seconds." % timeout)
        if place[1] is None:
            time.sleep(0.2)
            said = self.errors.strip()
            raise Wrong("The program ended%s" % (". It said last:\n" + said[-1500:] if said else " without saying why."))
        if isinstance(place[1].get("error"), dict):
            raise Answered(place[1]["error"])
        return place[1]["result"] if isinstance(place[1].get("result"), dict) else {}

    def begin(self):
        """Older programs often don't answer the new greeting at all, so after a moment they also get the old one."""
        end = time.monotonic() + HELLO
        n, new = self.ask("server/discover", self.filled({}))
        m = old = None
        while time.monotonic() < end and self.alive():
            if new[0].wait(0.1) and new[1] is not None and "result" in new[1]:
                if NEW not in (new[1]["result"].get("supportedVersions") or [NEW]):
                    break
                return
            if old is None and (new[0].is_set() or time.monotonic() > end - HELLO + 6):
                m, old = self.ask("initialize", self.HELLO)
            if old and old[0].wait(0.1) and old[1] is not None:
                try:
                    self.welcomed(self.result(m, old, 1))
                except Answered as e:
                    if new[0].is_set():
                        raise Wrong("It said: %s" % e)
                    old = [threading.Event(), None]  # a new one that is slow to start
                    continue
                return self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})
        if self.alive():
            raise Wrong("It didn't answer as an MCP server within %d seconds.%s" % (HELLO, " It said last:\n" + self.errors.strip()[-1500:] if self.errors.strip() else ""))
        if self._start_again():
            try:
                self.welcomed(self.result(*self.ask("initialize", self.HELLO), HELLO))
            except Answered as e:
                raise Wrong("It said: %s" % e)
            return self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.result(n, [threading.Event(), None], 0)

    def send(self, method, params, timeout, tool=None):
        try:
            return self.result(*self.ask(method, self.filled(params)), timeout)
        except Answered as e:
            raise Wrong("It said: %s" % e)

    def close(self):
        self.gone = True
        self.letters.put(None)
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.proc.wait(1)
        with contextlib.suppress(Exception):
            self.stop()
        with contextlib.suppress(OSError):
            self.proc.kill()
        self.proc.wait()


# ------------------------------------------------------------------------- signing in


def ways(issuer):
    """Where a sign-in service describes itself."""
    p = urllib.parse.urlsplit(issuer)
    base, path = "%s://%s" % (p.scheme, p.netloc), p.path.rstrip("/")
    return [base + "/.well-known/oauth-authorization-server" + path, base + "/.well-known/openid-configuration" + path] + ([base + path + "/.well-known/openid-configuration"] if path else [])


def find_service(url, challenge):
    """(what the server is called there, the sign-in service's description, the scopes to ask for)."""
    said = dict((k.lower(), v) for k, _, v in re.findall(r'(\w+)=("?)([^",]*)\2', challenge))
    p = urllib.parse.urlsplit(url)
    base, path = "%s://%s" % (p.scheme, p.netloc), p.path.rstrip("/")
    places = [said["resource_metadata"]] if said.get("resource_metadata") else []
    places += [base + "/.well-known/oauth-protected-resource" + path] + ([base + "/.well-known/oauth-protected-resource"] if path else [])
    near = is_near(url)
    about = next((d for d in (document(p, near) for p in places) if d), None)
    resource = urllib.parse.urlunsplit(p._replace(query="", fragment="")).rstrip("/") if path in ("", "/") else url.partition("?")[0]
    if about and isinstance(about.get("resource"), str):
        if not (url.rstrip("/") + "/").startswith(about["resource"].rstrip("/") + "/"):
            raise Wrong("Its sign-in is meant for another server: %s" % about["resource"][:200])
        resource = about["resource"]
    issuers = [i for i in (about or {}).get("authorization_servers") or [] if isinstance(i, str)] or [base]
    for issuer in issuers[:3]:
        address(issuer, "The address of its sign-in service", near)
        for place in ways(issuer):
            found = document(place, near)
            if found and found.get("authorization_endpoint") and found.get("token_endpoint") and (not about or found.get("issuer") == issuer):
                for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
                    if found.get(key):
                        found[key] = address(str(found[key]), "The address of its sign-in service", near)
                if "S256" not in (found.get("code_challenge_methods_supported") or ["S256"]):
                    raise Wrong("Its sign-in doesn't protect the way back (PKCE), so Qubane doesn't use it.")
                scopes = said.get("scope") or " ".join(s for s in (about or {}).get("scopes_supported") or [] if isinstance(s, str))
                return resource, found, scopes
    raise Wrong("It wants you to sign in, but doesn't say where. If it gave you a key or token, add that as a header: Authorization, with the value Bearer and your key.")


def token(service, form, client):
    headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    form = dict(form, client_id=client["id"])
    if client.get("secret"):
        if "client_secret_basic" in (service.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]) and client.get("way") != "client_secret_post":
            headers["Authorization"] = "Basic " + base64.b64encode(("%s:%s" % (urllib.parse.quote(client["id"], ""), urllib.parse.quote(client["secret"], ""))).encode()).decode()
        else:
            form["client_secret"] = client["secret"]
    status, _, body = fetch(service["token_endpoint"], urllib.parse.urlencode(form).encode(), headers)
    try:
        r = json.loads(body)
        assert isinstance(r, dict)
    except (ValueError, AssertionError):
        r = {}
    if status != 200 or not isinstance(r.get("access_token"), str):
        e = Wrong("Signing in didn't work: %s" % str(r.get("error_description") or r.get("error") or "status %d" % status)[:300])
        e.code = r.get("error")
        e.over = bool(r.get("error") or status in (400, 401)) and status < 500 and status not in (408, 429) and r.get("error") not in ("temporarily_unavailable", "server_error", "slow_down")  # some say no with status 200
        raise e
    return {"access": r["access_token"], "refresh": r.get("refresh_token"), "until": time.time() + float(r["expires_in"]) if isinstance(r.get("expires_in"), (int, float)) else None, "scope": r.get("scope")}


# ------------------------------------------------------------------------- all of them


class Servers:
    """What you set up, who uses it, and the connections."""

    def __init__(self, box, bus, port):
        self.box, self.store, self.bus, self.port = box, box.store, bus, port
        self.lock, self.open, self.signing, self.busy, self.turns, self.renewing = threading.RLock(), {}, {}, {}, {}, {}
        self.lists = {}  # (chat, server): tools that only a program in that chat's container has told of

    # -- what there is

    def all(self):
        return self.store.servers()

    def get(self, sid):
        s = next((s for s in self.all() if s["id"] == sid), None)
        if not s:
            raise SandboxError("That server isn't there any more.")
        return s

    def shown(self):
        """For the page. Keys and tokens never go there, only that they are set."""
        out = []
        for s in self.all():
            out.append({"id": s["id"], "name": s["name"], "kind": s["kind"], "address": s["address"], "always": bool(s["always"]), "problem": s["problem"], "names": sorted(s["secrets"]),
                        "client": s["auth"].get("own", {}).get("id", ""), "signed_in": bool(s["auth"].get("token")), "sign_in": bool(s["auth"].get("challenge")) and (not s["auth"].get("token") or bool(s["auth"].get("more"))), "looking": s["id"] in self.busy,
                        "tools": [{"name": t["name"], "about": " ".join(t["about"].split())[:300], "reads": t["reads"], "rule": self.rule(s, t)} for t in s["tools"]]})
        return out

    @staticmethod
    def rule(s, tool):
        """allow, ask or off. Unless you choose: what only reads is allowed, and the rest asks."""
        return s["rules"].get(tool["name"]) or ("allow" if tool["reads"] else "ask")

    def changed(self):
        with self.bus.lock:
            self.bus.send({"type": "servers", "chat": None, "servers": self.shown()})

    # -- setting them up

    def save(self, given, sid=None, beside=None):
        """beside: only look whether it could be saved, together with others that have these names."""
        with self.lock:
            s = self.get(sid) if sid else {"name": "", "kind": "online", "address": "", "always": 0, "secrets": {}, "auth": {}, "rules": {}}
            name = " ".join(str(given.get("name", s["name"])).split())
            kind, where = given.get("kind", s["kind"]), str(given.get("address", s["address"])).strip()
            if not re.fullmatch(r"[\w .&+()'-]{1,40}", name):
                raise SandboxError("The name can have up to 40 letters, digits and simple signs.")
            if any(o["name"].casefold() == name.casefold() and o["id"] != sid for o in self.all()) or name.casefold() in (beside or ()):
                raise SandboxError("There is a server with that name already.")
            if kind == "online":
                where = address(where if "://" in where else "https://" + where)
            elif kind == "local":
                try:
                    if not shlex.split(where):
                        raise SandboxError("It needs the command that starts it, such as npx -y @modelcontextprotocol/server-memory.")
                except ValueError:
                    raise SandboxError("A quote in the command has no end.")
            else:
                raise SandboxError("A server is online, or a program.")
            values = {}
            for key, value in (given.get("secrets") or {}).items():  # None: as it was. {"was": its name until now}: the same under another name
                key = str(key).strip()
                if not (TOKEN if kind == "online" else re.compile(r"[A-Za-z_]\w*")).fullmatch(key) or key.upper() == "QUBANE_RUN":
                    raise SandboxError("“%s” can't be the name of a %s." % (key[:60], "header" if kind == "online" else "variable"))
                value = s["secrets"].get(value.get("was") if isinstance(value, dict) else key, "") if value is None or isinstance(value, dict) else str(value)
                if re.search(r"[\r\n\0]", value):
                    raise SandboxError("The value of %s has a line break in it." % key)
                if kind == "online" and any(c > "\xff" for c in value):
                    raise SandboxError("The value of %s has letters in it that can't be sent in a header." % key)
                values[key] = value
            if "secrets" not in given:
                values = s["secrets"]
            auth = dict(s["auth"]) if kind == "online" and where == s["address"] else {}
            if "client" in given:
                own = {"id": str(given["client"] or "").strip(), "secret": str(given["client_secret"]) if given.get("client_secret") else auth.get("own", {}).get("secret", "")}
                if own["id"] != auth.get("own", {}).get("id", "") or given.get("client_secret"):
                    auth = {"own": own} if own["id"] else {}
            rules = {str(k): v for k, v in (given.get("rules") if isinstance(given.get("rules"), dict) else s["rules"]).items() if v in ("allow", "ask", "off")}
            values = {"name": name, "kind": kind, "address": where, "always": int(bool(given.get("always", s["always"]))), "secrets": values, "auth": auth, "rules": rules}
            if beside is not None:
                return None
            again = not sid or any(values[k] != s[k] for k in ("kind", "address", "secrets", "auth"))
            if again:
                values.update(problem="", tools=[])
            sid = sid or secrets.token_hex(4)
            self.store.set_server(sid, **values)
            if again:
                for state in [k for k, v in self.signing.items() if v["sid"] == sid]:
                    del self.signing[state]
        if again:
            self.shut(sid)
            self.look(sid)
        self.changed()
        return sid

    def paste(self, text):
        """The kind of settings that the page of a server gives for other programs: {"mcpServers": {name: {...}}}."""
        try:
            found = json.loads(text)
        except ValueError:
            raise SandboxError("That can't be read. It must be JSON, with { at the beginning and } at the end.")
        for key in ("mcpServers", "servers"):
            if isinstance(found, dict) and isinstance(found.get(key), dict):
                found = found[key]
        if isinstance(found, dict) and ("command" in found or "url" in found):
            found = {"New server": found}
        if not isinstance(found, dict) or not found or not all(isinstance(v, dict) and ("command" in v or "url" in v or "serverUrl" in v) for v in found.values()):
            raise SandboxError("There is no server in it. Each needs a command or a url.")
        ready = []
        for name, v in found.items():  # all of them first, so that it's all or nothing
            url = v.get("url") or v.get("serverUrl")
            more, args, named = v.get("headers" if url else "env") or {}, v.get("args") or [], [r["name"].casefold() for r in ready]
            try:
                if not url and not v.get("command"):
                    raise SandboxError("It needs a command or a url.")
                if not isinstance(more, dict) or not isinstance(args, list):
                    raise SandboxError("Its headers or env must be between { and }, and its args between [ and ].")
                ready.append({"name": re.sub(r"[^\w .&+()'-]", " ", name)[:40].strip() or "Server", "kind": "online" if url else "local", "address": url or shlex.join(map(str, [v["command"], *args])),
                              "secrets": {k: x if isinstance(x, str) else "" if x is None else json.dumps(x) for k, x in more.items()}})
                self.save(ready[-1], beside=named)
            except SandboxError as e:
                raise SandboxError("%s%s: %s" % ("Nothing was added. " if len(found) > 1 else "", name[:60], e))
        return [self.save(r) for r in ready]

    def delete(self, sid):
        self.get(sid)
        self.shut(sid)
        self.store.delete_server(sid)
        self.changed()

    # -- connections

    def shut(self, sid=None, cid=None):
        """End the connections of a server, or of a chat."""
        with self.lock:
            if cid is None:
                for one in [sid] if sid else [s["id"] for s in self.all()]:
                    self.turns[one] = self.turns.get(one, 0) + 1  # what is being connected right now is out of date as well
            gone = [self.open.pop(k) for k in list(self.open) if (sid is None or k[1] == sid) and (cid is None or k[0] == cid)]
            for k in [k for k in self.lists if (sid is None or k[1] == sid) and (cid is None or k[0] == cid)]:
                del self.lists[k]
        for c in gone:
            c.close()

    def _online(self, sid, where):
        """The headers for a request: those you set, and the token. where: the address they're for."""
        s = self.get(sid)
        if s["address"] != where:
            raise Wrong("Its address was changed meanwhile.")
        headers, t = dict(s["secrets"]), s["auth"].get("token")
        if t:
            if t.get("until") and t["until"] < time.time() + 60 and t.get("refresh"):
                t = self._refresh(sid, t["access"])
            headers["Authorization"] = "Bearer " + t["access"]
        return headers

    def _refresh(self, sid, used):
        """A new token. used: the one that has run out."""
        with self.lock:
            own = self.renewing.setdefault(sid, threading.Lock())  # not the lock for all: the sign-in service may be slow
        with own:
            s = self.get(sid)
            auth, old = s["auth"], s["auth"].get("token") or {}
            if old.get("access") != used and old:
                return old  # another call was faster
            if not old.get("refresh"):
                raise SignIn(auth.get("challenge") or "")
            try:
                new = token(auth["service"], {"grant_type": "refresh_token", "refresh_token": old["refresh"], "resource": auth["resource"]}, auth["client"])
            except Wrong as e:
                if not getattr(e, "over", False):
                    raise  # that may pass
                self._signed_out(sid, auth.get("challenge") or "Bearer", unknown=e.code in UNKNOWN)
                raise SignIn(auth.get("challenge") or "")
            new["refresh"] = new["refresh"] or old["refresh"]
            with self.lock:
                now = self.get(sid)
                if (now["auth"].get("token") or {}).get("access") != used:
                    raise Wrong("Its sign-in was changed meanwhile.")
                self.store.set_server(sid, auth=dict(now["auth"], token=new))
            return new

    def _signed_out(self, sid, challenge, unknown=False):
        """unknown: the sign-in service no longer knows Qubane, which registers anew the next time. An ID that you entered stays."""
        with self.lock:
            s = self.get(sid)
            self.store.set_server(sid, auth=dict({k: v for k, v in s["auth"].items() if k != "token" and not (unknown and k == "client")}, challenge=challenge), problem="")
        self.changed()

    @staticmethod
    def hidden(s, value, every=False):
        """A text or a result without the keys of a server. One that repeats them would show them to the model. every: also without the
        ordinary words among what is saved, as in earlier versions."""
        auth = s["auth"]
        keys = [k for name, v in s["secrets"].items() if every or is_secret(name, v) for k in (v, v.rpartition(" ")[2])] + [(auth.get("token") or {}).get(k) for k in ("access", "refresh")] + [(auth.get(k) or {}).get("secret") for k in ("own", "client")]
        keys = sorted({k for k in keys if k and len(k) >= 6}, key=len, reverse=True)

        def hide(v):
            if isinstance(v, str):
                for k in keys:
                    v = v.replace(k, "[key]")
                return v
            return [hide(x) for x in v] if isinstance(v, list) else {hide(k): hide(x) for k, x in v.items()} if isinstance(v, dict) else v
        return hide(value) if keys else value

    def described_by(self, s, tools):
        """Tools as a server lists them, without its keys in what it says about them. Names and inputs stay, or they couldn't be used."""
        return [dict(t, about=self.hidden(s, t["about"]), whole=True) for t in tools]

    @staticmethod
    def stale(s):
        """Were its tools saved by an earlier version, which also hid words in names and inputs? Nobody can use those."""
        return any("[key]" in json.dumps([t["name"], t["input"]]) and not t.get("whole") for t in s["tools"])

    def mended(self, s, tools):
        """What to save instead of tools that are stale. What you chose for one stays, and what asked before still asks."""
        old, known = {t["name"]: self.hidden(s, t["name"], every=True) for t in tools}, {t["name"]: t for t in s["tools"]}
        return {"tools": [dict(t, reads=t["reads"] and known.get(old[t["name"]], t)["reads"]) for t in tools], "rules": {**s["rules"], **{n: s["rules"][o] for n, o in old.items() if o in s["rules"]}}}

    def mend(self):
        """At the start: get those anew, in the background. One that doesn't answer now is asked when it's used."""
        for s in self.all():
            if self.stale(s):
                self.look(s["id"], quiet=True)

    def talk(self, sid, where, work):
        """Do something with a connection. When the server wants another sign-in, the token is renewed once."""
        for again in (False, True):
            try:
                return work(self.connection(sid, where))
            except SignIn as e:
                used = self.get(sid)["auth"].get("token") or {}
                if e.more and used:  # the token is still good for the rest, and a new one would allow no more
                    with self.lock:
                        auth = self.get(sid)["auth"]
                        if "scopes" not in auth:  # signed in with an earlier version, which didn't keep what it asked for. This tells it
                            auth.setdefault("before", auth.get("challenge") or "")
                        self.store.set_server(sid, auth=dict(auth, challenge=e.challenge, more=True))
                    self.changed()
                    raise
                if again or not used.get("refresh"):
                    self._signed_out(sid, e.challenge)
                    raise
                self._refresh(sid, used["access"])
            except Wrong as e:
                raise type(e)(self.hidden(self.get(sid), str(e)))

    def command(self, s, where):
        """(the command that starts a program in a chat's container, what has to be done to end it for sure)."""
        mark = secrets.token_hex(12)
        args = ["docker", "exec", "-i", "-w", "/workspace", "-e", "QUBANE_RUN=" + mark] + [a for k in s["secrets"] for a in ("-e", k)]
        return args + [self.box.container(where), "sh", "-c", "exec " + s["address"]], lambda: self.box._stop_run(where, mark)

    def trial(self, s):
        """The same in a container of its own that is gone afterwards: for looking at a program's tools without a chat."""
        name, b = "qubane-look-" + secrets.token_hex(6), self.box
        self.box._network_up()
        args = ["docker", "run", "--rm", "-i", "--pull", "never", "--name", name, "--label", "qubane.look=1", "--log-driver", "none", "--init", "--user", "%d:%d" % (b.uid, b.gid), "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--security-opt", "seccomp=" + SECCOMP, "--cpus", "%g" % min(2, b.limits()[1]), "--memory", "%dm" % (b.limits()[0] // 2), "--memory-swap", "%dm" % (b.limits()[0] // 2), "--pids-limit", "512",
                "--network", b.settings.network, "-e", "PATH=" + PROGRAMS, "-w", "/tmp"] + [a for d in b.settings.dns for a in ("--dns", d)] + [a for k in s["secrets"] for a in ("-e", k)]
        return args + [b.settings.image, "sh", "-c", "exec " + s["address"]], lambda: b._docker("rm", "-f", name, check=False)

    def connection(self, sid, where):
        """A connection that has said hello. where: the container for a program, or None for a trial."""
        with self.lock:
            s, turn = self.get(sid), self.turns.get(sid, 0)
            key = (where if s["kind"] == "local" else "", sid)
            c = self.open.get(key)
            if c and (s["kind"] == "online" or c.alive()):
                return c
            if c:
                self.open.pop(key)
        if c:
            c.close()
        c = Online(s["address"], lambda: self._online(sid, s["address"])) if s["kind"] == "online" else Program(*(lambda made: (made[0], s["secrets"], made[1]))(self.command(s, where) if where else self.trial(s)))
        try:
            c.begin()
        except BaseException:
            c.close()
            raise
        if s["kind"] == "local" and not where:
            return c
        with self.lock:
            late = self.turns.get(sid, 0) != turn
            there = c if late else self.open.setdefault(key, c)
        if late or there is not c:
            c.close()
        if late:
            raise Wrong("It was changed meanwhile. Try again.")
        return there

    def look(self, sid, quiet=False):
        """Ask a server for its tools in the background, because you added, changed or refreshed it. quiet: you didn't ask for it, so
        don't say when it doesn't work."""
        with self.lock:
            turn = self.turns.get(sid, 0)
            self.busy[sid] = mine = object()

        def keep(**values):
            with self.lock:
                if self.turns.get(sid, 0) == turn and any(s["id"] == sid for s in self.all()):
                    self.store.set_server(sid, **values)

        def work():
            try:
                s = self.get(sid)
                if s["kind"] == "online":
                    tools = self.talk(sid, None, lambda c: c.tools())
                else:
                    c = self.connection(sid, None)
                    try:
                        tools = c.tools()
                    finally:
                        c.close()
                with self.lock:
                    tools, s = self.described_by(s, tools), self.get(sid)
                    keep(problem="", at=time.time(), **(self.mended(s, tools) if self.stale(s) else {"tools": tools}))
            except SignIn:
                pass
            except SandboxError as e:
                if quiet:
                    log.warning("the tools of an MCP server couldn't be asked for: %s", self.hidden(s, str(e))[:300])
                else:
                    keep(problem=self.hidden(s, str(e))[:3000])
            except Exception as e:
                log.exception("MCP server %s", sid)
                keep(problem="Something went wrong inside Qubane: %s: %s" % (type(e).__name__, e))
            finally:
                with self.lock:
                    if self.busy.get(sid) is mine:
                        del self.busy[sid]
                self.changed()
        self.changed()
        threading.Thread(target=work, daemon=True).start()

    def look_again(self, s, cid, where):
        """The model wants to know a server's tools. This must not make anything easier: what asked before still asks. What a
        program in a chat's container says is only for that chat, because the model could have changed the program."""
        tools = self.described_by(s, self.talk(s["id"], where, lambda c: c.tools()))
        with self.lock:
            s = self.get(s["id"])
            if self.stale(s):
                new = self.mended(s, tools)
                self.store.set_server(s["id"], **({"rules": new["rules"]} if s["kind"] == "local" else dict(new, problem="", at=time.time())))
                if s["kind"] != "local":
                    return self.changed()
                s["tools"] = []
            known = {t["name"]: t for t in s["tools"]}
            if s["kind"] == "local":
                self.lists[cid, s["id"]] = [dict(t, reads=False) for t in tools if t["name"] not in known]
            else:
                new = [dict(t, reads=t["reads"] and known.get(t["name"], t)["reads"]) for t in tools]
                self.store.set_server(s["id"], tools=(new + [t for n, t in known.items() if n not in {x["name"] for x in new}])[:TOOLS], problem="", at=time.time())
        self.changed()

    def tools_of(self, s, cid):
        return ([] if self.stale(s) else s["tools"]) + (self.lists.get((cid, s["id"]), []) if s["kind"] == "local" else [])

    # -- signing in

    def sign_in(self, sid):
        """Returns the address of the page where you sign in."""
        s = self.get(sid)
        auth, back = s["auth"], "http://localhost:%d/signed-in" % self.port
        resource, service, scopes = find_service(s["address"], auth.get("challenge") or "")
        if auth.get("service", {}).get("issuer") == service.get("issuer"):  # with what you allowed before, because a server may only name what is missing
            had = find_service(s["address"], auth["before"])[2] if "before" in auth else auth.get("scopes") or ""
            scopes = " ".join(dict.fromkeys(had.split() + scopes.split()))
        client = auth.get("own") or (auth.get("client") if auth.get("client", {}).get("issuer") == service.get("issuer") and auth["client"].get("back") == back else None)
        if not client:
            if not service.get("registration_endpoint"):
                raise SandboxError("Its sign-in service only knows programs that were registered there by hand. Make an app there with the address %s to come back to, and enter its client ID here." % back)
            status, _, body = fetch(service["registration_endpoint"], json.dumps(dict({
                "client_name": "Qubane", "redirect_uris": [back], "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
                "token_endpoint_auth_method": "none", "application_type": "native"}, **({"scope": scopes} if scopes else {}))).encode(), {"Content-Type": "application/json", "Accept": "application/json"})
            try:
                r = json.loads(body)
                client = {"id": r["client_id"], "secret": r.get("client_secret") or "", "way": r.get("token_endpoint_auth_method"), "issuer": service.get("issuer"), "back": back}
            except (ValueError, KeyError, TypeError):
                raise Wrong("Its sign-in service didn't accept Qubane (status %d)." % status)
        state, proof = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        with self.lock:
            for old in [k for k, v in self.signing.items() if v["at"] < time.time() - 1800 or v["sid"] == sid]:
                del self.signing[old]
            self.signing[state] = {"sid": sid, "address": s["address"], "at": time.time(), "proof": proof, "service": service, "client": client, "resource": resource, "back": back, "scopes": scopes}
        ask = {"response_type": "code", "client_id": client["id"], "redirect_uri": back, "state": state, "resource": resource, "code_challenge_method": "S256",
               "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(proof.encode()).digest()).decode().rstrip("=")}
        if scopes:
            ask["scope"] = scopes + (" offline_access" if "offline_access" in (service.get("scopes_supported") or []) and "offline_access" not in scopes.split() else "")
        there = service["authorization_endpoint"]
        return there + ("&" if "?" in there else "?") + urllib.parse.urlencode(ask)

    def signed_in(self, query):
        """You come back from there. Returns the server's name. Only who has the state that was made for this gets this far."""
        given = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
        with self.lock:
            p = self.signing.pop(given.get("state", ""), None)
        if not p or p["at"] < time.time() - 1800:
            raise SandboxError("This sign-in isn't open any more. Begin it again in Settings.")
        issuer = p["service"].get("issuer")
        if given.get("iss", issuer) != issuer or "iss" not in given and p["service"].get("authorization_response_iss_parameter_supported") is True:
            raise SandboxError("The answer came from another sign-in service than the one that was asked, so it wasn't used.")
        if given.get("error") == "invalid_scope":  # perhaps one from before isn't there any more. The next time only what the server names is asked for
            with self.lock:
                self.store.set_server(p["sid"], auth={k: v for k, v in self.get(p["sid"])["auth"].items() if k not in ("scopes", "before")})
        if not given.get("code"):
            raise SandboxError("Signing in didn't work: %s" % (given.get("error_description") or given.get("error") or "no reason given")[:300])
        got = token(p["service"], {"grant_type": "authorization_code", "code": given["code"], "redirect_uri": p["back"], "code_verifier": p["proof"], "resource": p["resource"]}, p["client"])
        with self.lock:
            s = self.get(p["sid"])
            if s["address"] != p["address"]:
                raise SandboxError("The address of %s was changed meanwhile. Sign in again." % s["name"])
            keep = {k: p["service"].get(k) for k in ("issuer", "token_endpoint", "token_endpoint_auth_methods_supported")}
            self.store.set_server(p["sid"], problem="", auth=dict({k: v for k, v in s["auth"].items() if k not in ("more", "before")}, token=got, service=keep, client=p["client"], resource=p["resource"], scopes=p["scopes"] or str(got["scope"] or "")))
        self.shut(p["sid"])
        self.look(p["sid"])
        return s["name"]

    def sign_out(self, sid):
        s = self.get(sid)
        self.store.set_server(sid, tools=[], problem="", auth={k: v for k, v in s["auth"].items() if k in ("own", "challenge")})
        self.shut(sid)
        self.look(sid)

    # -- for the chats

    def of(self, chat):
        """[(server, tools you allowed for this chat)]"""
        on = json.loads(chat["servers"] or "{}")
        return [(s, on[s["id"]]) for s in self.all() if s["id"] in on]

    def use(self, cid, sid, on):
        with self.lock:
            self.get(sid)
            now = json.loads(self.store.chat(cid)["servers"] or "{}")
            if on:
                now.setdefault(sid, [])
            else:
                now.pop(sid, None)
            self.store.update(cid, servers=json.dumps(now))
        if not on:
            self.shut(sid, cid)

    def allow(self, cid, sid, tool):
        with self.lock:
            now = json.loads(self.store.chat(cid)["servers"] or "{}")
            if sid in now and tool not in now[sid]:
                now[sid].append(tool)
                self.store.update(cid, servers=json.dumps(now))

    def new_chat(self):
        return json.dumps({s["id"]: [] for s in self.all() if s["always"]})

    def find(self, chat, name):
        used = self.of(chat)
        wanted = " ".join(str(name or "").split()).casefold()
        found = next((x for x in used if x[0]["name"].casefold() == wanted), None)
        if not found:
            raise SandboxError("This chat has no MCP server called %s. %s" % (name, "It has: %s." % ", ".join(s["name"] for s, _ in used) if used else "The user hasn't connected any."))
        return found

    # -- in words, for the model

    ALL, PART = 14000, 26000  # characters: all inputs in full, or only names and what they're for

    def described(self, chat, local=True):
        """What the model is told about the servers of a chat, or None."""
        used = [s for s, _ in self.of(chat) if local or s["kind"] == "online"]
        if not used:
            return None
        lists = [(s, [t for t in self.tools_of(s, chat["id"]) if self.rule(s, t) != "off"]) for s in used]
        full = "\n\n".join("%s:\n%s" % (s["name"], "\n".join("- %s: %s\n  Input: %s" % (t["name"], " ".join(t["about"].split())[:1500], json.dumps(plain(t["input"]), ensure_ascii=False)) for t in tools) or self._none(s, chat)) for s, tools in lists)
        if len(full) <= self.ALL:
            return full
        out, room = [], self.PART // len(lists)
        for s, tools in lists:
            lines, size = [], 0
            for t in tools:
                line = "- %s: %s" % (t["name"], re.split(r"(?<=[.!?])\s|\n", t["about"].strip())[0][:200])
                size += len(line)
                if size > room:
                    lines.append("- and %d more. Use look without a tool to see them all." % (len(tools) - len(lines)))
                    break
                lines.append(line)
            out.append("%s:\n%s" % (s["name"], "\n".join(lines) or self._none(s, chat)))
        return "Before you use a tool for the first time, get its input with look.\n\n" + "\n\n".join(out)

    def _none(self, s, chat):
        return "- (it has no tools that you may use)" if self.tools_of(s, chat["id"]) else "- (its tools aren't known yet. Use look to connect to it.)"

    def looked(self, chat, name, tool, where):
        s, _ = self.find(chat, name)
        there = self.tools_of(s, chat["id"])
        if not there or tool and not any(t["name"] == tool for t in there):
            self.look_again(s, chat["id"], where)
            s = self.get(s["id"])
        tools = [t for t in self.tools_of(s, chat["id"]) if self.rule(s, t) != "off" and tool in (None, "", t["name"])]
        if tool and not tools:
            raise SandboxError("%s has no tool %s that you may use." % (s["name"], tool))
        return ("\n\n".join("%s: %s\nInput: %s" % (t["name"], t["about"], json.dumps(plain(t["input"]), ensure_ascii=False)) for t in tools) if tool else
                "\n".join("- %s: %s" % (t["name"], " ".join(t["about"].split())[:300]) for t in tools)) or "It has no tools that you may use."

    def call(self, sid, tool, given, where):
        """Returns (the text, the pictures, whether it failed)."""
        try:
            r = self.talk(sid, where, lambda c: c.call(tool, given))
        except Outdated:  # it wants other headers now. Its new description says which
            self.look_again(self.get(sid), None, where)
            now = next(t for t in self.get(sid)["tools"] if t["name"] == tool["name"])
            if now["reads"] != tool["reads"]:  # it wasn't allowed as what it is now
                raise
            r = self.talk(sid, where, lambda c: c.call(now, given))
        r = self.hidden(self.get(sid), r)
        texts, content = [], []
        for c in r.get("content") or ():
            if not isinstance(c, dict):
                continue
            inner = c.get("resource") if isinstance(c.get("resource"), dict) else {}
            if c.get("type") == "text":
                texts.append(str(c.get("text", "")))
            elif c.get("type") == "image" and c.get("mimeType") in ("image/png", "image/jpeg", "image/gif", "image/webp") and isinstance(c.get("data"), str) and len(c["data"]) < 5 << 20:
                size = too_large(c["data"])
                if size:  # it would make every later message fail
                    texts.append("[It also gave a picture of %d x %d pixels, which is too large to be shown to you.]" % size)
                    continue
                content.append({"type": "image", "source": {"type": "base64", "media_type": c["mimeType"], "data": c["data"]}})
            elif isinstance(inner.get("text"), str):
                texts.append("[%s]\n%s" % (inner.get("uri", "resource"), inner["text"]))
            elif c.get("type") == "resource_link":
                texts.append("[Link: %s, %s]" % (c.get("name", ""), c.get("uri", "")))
            else:
                texts.append("[It also gave %s, which can't be shown here.]" % (c.get("mimeType") or inner.get("mimeType") or c.get("type") or "something"))
        if not texts and "structuredContent" in r:
            texts.append(json.dumps(r["structuredContent"], ensure_ascii=False))
        if len(content) > 5:
            texts.append("[It gave %d pictures. Only the first 5 are shown to you.]" % len(content))
        return "\n".join(texts), content[:5], bool(r.get("isError"))


def plain(schema):
    """An input without what only matters to programs, to keep it short."""
    if isinstance(schema, dict):
        return {k: plain(v) for k, v in schema.items() if k not in ("$schema", "x-mcp-header", "$id") and not (k == "title" and isinstance(v, str))}
    return [plain(v) for v in schema] if isinstance(schema, list) else schema
