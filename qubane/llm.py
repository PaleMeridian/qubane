"""Talking to models. Every connection takes a request in the form of Anthropic's Messages API, and gives the reply as the
events of that API. Claude Code keeps the conversation itself; the others get all of it with each request.

What a model needs back later, but isn't for you, stands in a reply as {"type": "kept", "by": who, "block": ...}: signed or
encrypted reasoning. Only the same model of the same connection gets it again."""

import datetime
import contextlib
import hashlib
import http.client
import json
import logging
import re
import socket
import ssl
import threading
import urllib.parse

from . import windows
from .settings import CACHES

log = logging.getLogger("qubane")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
EFFORT_NAMES = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "Extra high", "max": "Max"}
PASSING = ("overloaded_error", "rate_limit_error", "api_error", "timeout_error", "connection", "spending_limit")  # errors that can go away by themselves


class ModelError(Exception):
    """kind is the API's error type, or "connection" when the other side didn't answer properly. final: trying again soon won't help.
    until: when it's over, if that's known."""

    def __init__(self, kind, message, param="", after=None, final=False):
        super().__init__(message)
        self.kind, self.param, self.after, self.final, self.until = kind, param or "", after, final, None


class SocketConnection(http.client.HTTPConnection):
    """HTTP over a socket in a folder, which only programs of yours can open."""

    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


LATE = "It didn't answer in time."


def ask(url, method, headers, body=None, timeout=90, path=None, hold=None):
    """Returns (connection, response). path: a socket to use instead of the address in url. hold(conn) is called as soon as
    there is a connection, because the answer can be long in coming."""
    where = urllib.parse.urlsplit(url)
    try:
        if path:
            conn = SocketConnection(path, min(timeout, 20))
        else:
            conn = (http.client.HTTPSConnection if where.scheme == "https" else windows.Connection)(where.hostname, where.port, timeout=min(timeout, 20))
    except (ValueError, http.client.HTTPException) as e:
        raise ModelError("connection", str(e))
    headers = dict({"accept": "application/json, text/event-stream"}, **dict(headers, **{"user-agent": "Qubane"}))
    if body is not None and not isinstance(body, bytes):
        body = json.dumps(body).encode()
        headers["content-type"] = "application/json"
    try:
        conn.connect()
        conn.sock.settimeout(timeout)
        conn.link = conn.sock  # it's no longer in conn when the other side says that it closes the connection after the answer
        with contextlib.suppress(OSError):
            conn.link.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        if hold:
            hold(conn)
        conn.request(method, where.path + ("?" + where.query if where.query else ""), body, headers)
        return conn, conn.getresponse()
    except TimeoutError:
        conn.close()
        raise ModelError("connection", LATE, final=True)
    except (OSError, http.client.HTTPException, ValueError) as e:
        conn.close()
        raise ModelError("connection", str(e) or type(e).__name__)


def cutter(conn):
    def close():
        with contextlib.suppress(OSError, AttributeError):
            conn.link.shutdown(socket.SHUT_RDWR)
    return close


def raw(response, most=100000):
    """An answer that isn't a stream, such as an error."""
    try:
        return response.read(most)
    except TimeoutError:
        raise ModelError("connection", LATE, final=True)
    except (OSError, http.client.HTTPException) as e:
        raise ModelError("connection", "The connection broke: %s" % (e or type(e).__name__))


def events(response, most=64 << 20):
    """The events of a stream, as they come. most: bytes of one of them."""
    try:
        while True:
            line = response.readline(most + 1)
            if not line or line.startswith(b"data:") and line[5:].strip() == b"[DONE]":  # some keep the connection open after that
                return
            if len(line) > most:
                raise ValueError("it sent something far too long")
            if line.startswith(b"data:") and line[5:].strip():
                event = json.loads(line[5:])
                if isinstance(event, dict):
                    yield event
    except TimeoutError:
        raise ModelError("connection", LATE, final=True)
    except (OSError, ssl.SSLError, http.client.HTTPException, ValueError) as e:
        raise ModelError("connection", "The connection broke: %s" % (e or type(e).__name__))


def read(response, most=20 << 20):
    try:
        return json.loads(response.read(most))
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise ModelError("connection", str(e) or type(e).__name__)


# ---------------------------------------------------------------- getting a conversation ready

# One pixel. Pictures that Claude Code already got are replaced by it, or a chat with many would become too large to send.
# It only matters there that there was a picture.
SEEN = {"type": "base64", "media_type": "image/png",
        "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="}
NO_REPLY = "(no reply)"
GONE = {"type": "text", "text": "[An earlier picture that is no longer included.]"}
MOST_PICTURES, MOST_BYTES = 20, 20 << 20


def moment(text):
    """Seconds for a time like 2026-12-31T10:00:00Z. None for what isn't one."""
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def as_text(blocks):
    """The same blocks, with tools' results as plain messages."""
    out = []
    for b in blocks:
        if b["type"] != "tool_result":
            out.append(b)
        elif isinstance(b["content"], str):
            out.append({"type": "text", "text": "Result of a tool call:\n" + b["content"]})
        else:
            out += [{"type": "text", "text": "Result of a tool call:"}] + b["content"]
    return out


def pictures(blocks, change):
    """The same blocks, with change(picture) for every picture in them."""
    return [change(b) if b["type"] == "image" else dict(b, content=pictures(b["content"], change)) if b["type"] == "tool_result" and isinstance(b["content"], list) else b for b in blocks]


def for_claude_code(messages):
    """Without pictures that were seen, and without what only other connections understand."""
    new, out = max([n for n, m in enumerate(messages) if m["role"] == "assistant"], default=-1), []
    for n, m in enumerate(messages):
        content = [{k: v for k, v in b.items() if k != "phase"} for b in m["content"] if b["type"] != "kept"] or [{"type": "text", "text": NO_REPLY}]
        out.append(dict(m, content=pictures(content, lambda b: {"type": "image", "source": SEEN}) if n < new else content))
    return out


def whole(messages, by=None, after=0):
    """A conversation as an API wants it: turns alternate, every call has its result right behind it, and nothing is empty.
    by: whose kept blocks go along, except those in the first "after" messages, which were refused before."""
    messages = [m if n >= after else dict(m, content=[b for b in m["content"] if b["type"] != "kept"]) for n, m in enumerate(messages)]
    turns = []
    for m in messages:
        if turns and turns[-1]["role"] == m["role"]:
            turns[-1]["content"] = turns[-1]["content"] + m["content"]
        else:
            turns.append({"role": m["role"], "content": m["content"]})
    out, open_calls = [], set()
    for n, m in enumerate(turns):
        content = []
        if m["role"] == "assistant":
            answered = {b["tool_use_id"] for b in turns[n + 1]["content"] if b["type"] == "tool_result"} if n + 1 < len(turns) else set()
            for b in m["content"]:
                if b["type"] == "kept":
                    content += [b] if b["by"] == by else []
                elif b["type"] == "tool_use" and b["id"] not in answered:  # Claude Code told Claude what was wrong with it, and it went on
                    content.append({"type": "text", "text": "[A call of %s that didn't run.]" % b["name"]})
                elif b["type"] != "text" or b["text"].strip():
                    content.append(b)
            while content and content[-1]["type"] == "kept":  # reasoning that nothing came of
                content.pop()
            open_calls = {b["id"] for b in content if b["type"] == "tool_use"}
        else:
            results, rest = [], []
            for b in m["content"]:
                if b["type"] == "tool_result" and b["tool_use_id"] in open_calls:
                    open_calls.discard(b["tool_use_id"])
                    results.append({k: v for k, v in b.items() if k != "end_turn"})
                else:
                    rest += as_text([b])
            content = results + [b for b in rest if b["type"] != "text" or b["text"].strip()]
        out.append({"role": m["role"], "content": content or [{"type": "text", "text": NO_REPLY}]})
    return fitting(out)


def shorter(messages, step):
    """A conversation that is too long to be summarized, with less in it: at first without pictures and with short results of
    tools, then without the oldest part, of which more is left out at each step."""
    def cut(b):
        if b["type"] != "tool_result":
            return b
        text = b["content"] if isinstance(b["content"], str) else "\n".join(c.get("text", "[a picture]") for c in b["content"])
        return dict(b, content=text if len(text) < 3000 else text[:1500] + "\n[...]\n" + text[-1000:])
    last = messages[-1:]
    old = [dict(m, content=[GONE if b["type"] == "image" else cut(b) for b in m["content"] if b["type"] != "kept"]) for m in messages[:-1]]
    gone = len(old) - len(old) // 2 ** step
    old = old[gone:]
    if gone:
        old.insert(0, {"role": "user", "content": [{"type": "text", "text": "[The conversation was too long, so its oldest part isn't here.]"}]})
    return old + last


def fitting(messages):
    """Leave out the oldest pictures when there are many. They go in large steps, because what was sent before has to stay
    the same for as long as possible: the service only reads what is new when the beginning is unchanged."""
    weights = []
    for m in messages:
        pictures(m["content"], lambda b: weights.append(max(len(b["source"]["data"]) / MOST_BYTES, 1 / MOST_PICTURES)) or b)
    steps, total = [], 0.0
    for w in weights:
        steps.append(int(total * 2 + 1e-6))
        total += w
    if not steps or total <= 1:
        return messages
    order = iter(steps)
    return [dict(m, content=pictures(m["content"], lambda b: b if next(order) >= steps[-1] - 1 else GONE)) for m in messages]


# ---------------------------------------------------------------- connections

class Link:
    """One way to reach models. id stands in front of its models' names."""
    id = name = ""
    paid = False    # do its replies cost money each?
    direct = True   # does it get the whole conversation each time?

    def __init__(self, settings):
        self.settings = settings

    def account(self):
        return ""

    def identity(self):
        """Which service and account it is now. Something else after a change of either."""
        return ""

    def mark(self, model):
        """Who wrote a reply, for the blocks that only the same one can use."""
        return "%s:%s@%s" % (self.id, model, hashlib.sha256(repr(self.identity()).encode()).hexdigest()[:8])

    def interrupt(self, session):
        return False

    def usage(self):
        raise ModelError("none", "This connection doesn't tell how much of a plan is used.")

    def explain(self, e):
        text = str(e)
        if e.kind == "connection":
            text = re.sub(r"\[Errno -?\d+\] ", "", text)
            return "Qubane can't reach %s%s. %s" % (self.name, " at " + self.account() if "://" in self.account() else "", "Nothing answers there%s. Is it running?" % (", neither in Qubane's Linux nor on Windows" if "also on Windows" in text else "") if "refused" in text else text)
        if e.kind == "overloaded_error":
            return "%s is overloaded right now. Try again in a moment." % self.name
        if e.kind == "not_found_error":
            return "%s doesn't have this model, or not for your account: %s" % (self.name, text)
        if e.kind == "authentication_error":
            return "%s didn't accept the key. Check it in Settings, under Connections." % self.name
        if e.kind == "rate_limit_error" and not e.final:
            return "You've reached a usage limit. " + text
        return text


CLAUDE_MODELS = [{"id": "claude-%s-%d-%d" % m, "name": "Claude %s %d.%d" % (m[0].title(), *m[1:])} for m in (("opus", 5, 6), ("sonnet", 5, 6), ("opus", 5, 5), ("sonnet", 5, 5), ("haiku", 5, 5))]


class ClaudeSessions(Link):
    """Claude Code, through the program in its container (image/claude/sessions.py). Who uses this says where that is."""
    id, name, direct = "claude", "Claude Code", False

    def where(self):
        """Its address and its socket. None for the socket when there is only an address."""
        raise NotImplementedError

    def explain(self, e):
        if e.kind == "overloaded_error":
            return "Claude is overloaded right now. Try again in a moment."
        return super().explain(e) if e.kind == "rate_limit_error" else str(e)

    def _open(self, method, path, body=None, headers=None, timeout=90, hold=None):
        """It sends something at least every 10 seconds."""
        url, sock = self.where()
        conn, response = ask(url + path, method, headers or {}, body, timeout, sock, hold)
        if response.status != 200:
            with contextlib.closing(conn):
                raise self._error(response)
        return conn, response

    def _error(self, response):
        text = raw(response).decode(errors="replace")
        try:
            error = json.loads(text)["error"]
            return ModelError(error.get("type") or "api_error", error.get("message") or text[:300])
        except (ValueError, KeyError, TypeError, AttributeError):
            return ModelError("connection", "It answered with status %d." % response.status)

    def stream(self, body, session, compact=False, opened=None):
        """Yields the events of one reply as dicts. opened(close) is called with a function that cuts the connection."""
        conn, response = self._open("POST", "/v1/messages", dict(body, messages=for_claude_code(body["messages"])), {"x-session": session, "x-qubane": "summary" if compact else "chat"},
                                    hold=lambda conn: opened and opened(cutter(conn)))
        with contextlib.closing(conn):
            done = False
            for event in events(response):
                if event.get("type") == "error":
                    error = event.get("error") or {}
                    raise ModelError(error.get("type") or "api_error", error.get("message") or "unknown error")
                done = done or event.get("type") == "message_stop"
                yield event
            if not done:
                raise ModelError("connection", "The connection ended in the middle of a reply.")

    def interrupt(self, session):
        """Stop what Claude is doing in this chat. Returns whether that worked."""
        try:
            conn, response = self._open("POST", "/interrupt", {}, {"x-session": session}, timeout=130)
        except ModelError as e:
            if e.kind == "connection":
                raise
            return False
        with contextlib.closing(conn):
            response.read()
            return True

    def ask(self, model, system, text, timeout=60, most=200):
        """One question without a conversation, such as for a title. Returns the answer and what it used."""
        conn, response = self._open("POST", "/v1/messages", {"model": model, "system": system, "messages": [{"role": "user", "content": text}]}, {"x-qubane": "question"}, timeout=timeout)
        with contextlib.closing(conn):
            return answered(read(response))

    def usage(self):
        """The limits of your plan, as Claude Code last reported them: {"windows": {name: {"utilization", "resets_at", "updated"}}, "now"}."""
        conn, response = self._open("GET", "/usage", timeout=10)
        with contextlib.closing(conn):
            return read(response)

    def models(self):
        self.where()  # says so when it isn't there
        return CLAUDE_MODELS


def answered(answer):
    try:
        return "".join(b.get("text", "") for b in answer["content"]), answer.get("usage") or {}
    except (KeyError, TypeError, AttributeError) as e:
        raise ModelError("connection", str(e))


UNSEEN = {"type": "text", "text": "[A picture. This model can't see pictures.]"}
REFUSED = ("invalid_request_error", "not_found_error", "permission_error")  # what services answer when a model can't do something


class Direct(Link):
    """A service that is asked without anything in between. So this also tries again after short failures, which Claude Code
    does by itself, and leaves out what a model refuses."""
    waits = (1, 3, 8, 20)

    def __init__(self, settings):
        super().__init__(settings)
        self.learned = {}  # what a model was found not to accept, by its name
        self.noted = set()  # the efforts that were said not to be there: (chat, model, effort)
        self.refused = {}  # chats in which kept blocks were refused: how many messages there were then

    def limits(self, model):
        """What is known of a model: {"efforts": [...], "context": n, "out": n}. Filled in by whoever has the list."""
        return {}

    def effort(self, model, wanted):
        """The highest effort up to the wanted one that this model has."""
        have = [e for e in self.limits(model).get("efforts") or EFFORTS if e not in self.learned.get(model, {}).get("efforts", ())]
        good = [e for e in have if EFFORTS.index(e) <= EFFORTS.index(wanted)]
        return good[-1] if good else have[0] if have else None

    def learn(self, model, what, value=True):
        """Remember what a model doesn't accept. Returns False when that was known, so the same request isn't sent forever."""
        known = self.learned.setdefault(model, {})
        if what == "efforts":
            if value is None or value in known.setdefault("efforts", []):
                return False
            known["efforts"].append(value)
            return True
        new, known[what] = what not in known, value
        return new

    def _note(self, body, session):
        """Say once in a chat that the model works with another effort than the chosen one."""
        model, wanted = body["model"], body["output_config"]["effort"]
        have = self.effort(model, wanted)
        if have and have != wanted and session and not self.learned.get(model, {}).get("no effort") and (session, model, wanted) not in self.noted:
            self.noted.add((session, model, wanted))
            yield {"type": "note", "text": "%s doesn't have the effort %s, so it works with %s." % (body.get("called") or model, EFFORT_NAMES[wanted], EFFORT_NAMES[have])}

    def _seen(self, body):
        """The request without pictures, for a model that doesn't take any."""
        if self.learned.get(body["model"], {}).get("no pictures") or self.limits(body["model"]).get("blind"):
            return dict(body, messages=[dict(m, content=pictures(m["content"], lambda b: UNSEEN)) for m in body["messages"]])
        return body

    def adapt(self, e, body):
        """The service refused the request. Can it be asked in another way? Returns whether to try again."""
        return False

    def stream(self, body, session, compact=False, opened=None):
        stopped, holds = threading.Event(), {}

        def close():
            stopped.set()
            if "close" in holds:
                holds["close"]()

        def hold(conn):
            holds["close"] = cutter(conn)
            if stopped.is_set():
                holds["close"]()
        if opened:
            opened(close)
        tries, began, body = 0, False, dict(body)
        if self.refused.get(session, 0) > len(body["messages"]):  # it was summarized or taken back since
            del self.refused[session]
        body["after"] = self.refused.get(session, 0)
        while True:
            knew = json.dumps(self.learned.get(body["model"], {}))
            body["sent"] = self.effort(body["model"], body["output_config"]["effort"])  # another request may learn something meanwhile
            try:
                for event in self.once(body, session, hold):
                    if not began:
                        began = True
                        if body.get("bare"):
                            self.refused[session] = len(body["messages"])
                        yield from self._note(body, session)
                    yield event
                return
            except (KeyError, IndexError, TypeError, AttributeError) as e:
                log.exception("%s sent something that isn't understood", self.name)
                raise ModelError("connection", "It sent something that can't be understood: %s" % type(e).__name__)
            except ModelError as e:
                if stopped.is_set() or began:
                    raise
                blind = e.kind in REFUSED and re.search(r"image|vision", str(e), re.I) and re.search(r"support|modalit", str(e), re.I) and not re.search(r"format|type|large|size", str(e), re.I) and self.learn(body["model"], "no pictures")
                if blind or e.kind == "invalid_request_error" and (self.adapt(e, body) or json.dumps(self.learned.get(body["model"], {})) != knew):  # or another request found it out meanwhile
                    continue
                if e.kind not in PASSING or e.final or tries >= len(self.waits) or (e.after or 0) > 60:
                    raise
                if getattr(e, "used", None):  # it's asked anew, and pays for both
                    yield {"type": "spent", "usage": e.used}
                stopped.wait(max(self.waits[tries], e.after or 0))
                if stopped.is_set():
                    raise
                tries += 1


def leveled(text):
    """Is an error about one level of effort, and not about there being any?"""
    return bool(re.search(r"\blevels?\b|unsupported value|unsupported_value|[\"'`](low|medium|high|xhigh|max)[\"'`]", text, re.I))


def seconds(headers):
    try:
        return float(headers.get("retry-after"))
    except (TypeError, ValueError):
        return None


class Keyed(Direct):
    """An API with an address and a key: the company's own, which stands in the settings under its kind, or another service
    that works the same way. service: {"id", "name", "kind", "url", "key"}, as in the settings under services."""
    paid, kind, home = True, "", ""
    keeps = True  # can it be told how long to keep a chat cached?

    def __init__(self, settings, service=None):
        super().__init__(settings)
        self.service = service
        if service:
            self.id, self.name = service["id"], service["name"]

    @property
    def url(self):
        return self.service["url"] if self.service else getattr(self.settings, self.kind + "_url")

    @property
    def key(self):
        return self.service["key"] if self.service else getattr(self.settings, self.kind + "_key")

    @property
    def cache(self):
        """How long it keeps a chat cached. Its own time, or the usual one of its kind."""
        return self.service.get("cache") or CACHES[self.kind][0] if self.service else getattr(self.settings, "cache_" + self.kind, CACHES[self.kind][0])

    def connected(self):
        return bool(self.key) or self.url != self.home

    def account(self):
        return "" if self.url == self.home else self.url

    def identity(self):
        return self.url, self.key


class Anthropic(Keyed):
    id = kind = "anthropic"
    name, home = "Anthropic API", "https://api.anthropic.com"

    def _open(self, method, path, body=None, timeout=300, hold=None, session=None):
        url, key = self.url.rstrip("/").removesuffix("/v1"), self.key
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        if url != self.home:
            if key:  # other services want it like this
                headers["authorization"] = "Bearer " + key
            if session:  # some keep a conversation by this, and read it from their cache only then
                headers["x-claude-code-session-id"] = session
        return ask(url + path, method, headers, body, timeout, hold=hold)

    def _error(self, response):
        text = raw(response).decode(errors="replace")
        kinds = {401: "authentication_error", 403: "permission_error", 404: "not_found_error", 408: "timeout_error", 429: "rate_limit_error", 529: "overloaded_error", 503: "overloaded_error"}
        kind = kinds.get(response.status, "api_error" if response.status >= 500 else "invalid_request_error")
        try:
            error = json.loads(text)["error"]
            return ModelError(error.get("type") if response.status != 401 and error.get("type") in {*kinds.values(), "invalid_request_error", "api_error", "billing_error"} else kind, str(error.get("message") or text[:300]), after=seconds(response.headers))
        except (ValueError, KeyError, TypeError, AttributeError):
            return ModelError(kind, "%s answered with status %d%s" % (self.name, response.status, ": " + text[:300] if text.strip() and "<" not in text else "."), after=seconds(response.headers))

    def adapt(self, e, body):
        text, model = str(e).lower(), body["model"]
        if re.search(r"\bttl\b", text):
            return self.learn(model, "no ttl")
        if "effort" in text:
            return self.learn(model, "efforts", body["sent"]) if leveled(text) and body.get("sent") else self.learn(model, "no effort")
        if "adaptive" in text:
            return self.learn(model, "budget")
        if ("signature" in text or "thinking" in text) and not body.get("bare"):  # reasoning that it can't use any more
            body["bare"] = True
            return True
        return False

    def translate(self, body):
        """The request for the API itself: with marks up to where it should remember the conversation."""
        body = self._seen(body)
        model, limits = body["model"], self.limits(body["model"])
        known, most = self.learned.get(model, {}), min(body["max_tokens"], limits.get("out") or body["max_tokens"])
        messages = [dict(m, content=[b["block"] if b["type"] == "kept" else {k: re.sub(r"[^\w-]", "_", v, flags=re.A) if k in ("id", "tool_use_id") else v for k, v in b.items() if k != "phase"} for b in m["content"]])  # ids of other services can have signs that this API refuses
                    for m in whole(body["messages"], None if body.get("bare") else body.get("by"), body.get("after", 0))]
        long = self.cache == "1h" and not body.get("steady") and not known.get("no ttl")
        mark = {"cache_control": dict({"type": "ephemeral"}, **({"ttl": "1h"} if long else {}))}
        for n in [n for n, m in enumerate(messages) if m["role"] == "user"][-2:]:  # what the last request ended with, and what this one does
            messages[n]["content"] = messages[n]["content"][:-1] + [dict(messages[n]["content"][-1], **mark)]
        out = {"model": model, "max_tokens": most, "messages": messages, "stream": True, "system": [dict({"type": "text", "text": body["system"]}, **mark)]}
        for name in ("tools", "tool_choice"):
            if body.get(name):
                out[name] = body[name]
        effort = self.effort(model, body["output_config"]["effort"])
        if known.get("budget") or limits.get("adaptive") is False:  # an older model, which wants a number of tokens to think with
            if limits.get("thinks") is not False:
                out["thinking"] = {"type": "enabled", "budget_tokens": min({"low": 4000, "medium": 10000, "high": 20000, "xhigh": 32000, "max": 48000}[body["output_config"]["effort"]], most // 2)}
        else:
            out["thinking"] = body["thinking"]
            if effort and not known.get("no effort"):
                out["output_config"] = {"effort": effort}
        return out

    def once(self, body, session, hold):
        conn, response = self._open("POST", "/v1/messages", self.translate(body), hold=hold, session=session)
        used = {}
        with contextlib.closing(conn):
            if response.status != 200:
                raise self._error(response)
            try:
                yield from self._told(response, used)
            except ModelError as e:  # what was read and written until then costs money as well
                if "letters" in used:
                    e.used = dict({k: v for k, v in used.items() if k != "letters"}, output_tokens=used["letters"] // 4)
                raise

    def _told(self, response, used):
        thoughts, done = {}, False
        for event in events(response):
            kind, n = event.get("type"), event.get("index")
            if kind == "error":
                error = event.get("error") or {}
                raise ModelError(error.get("type") or "api_error", error.get("message") or "unknown error")
            if kind == "ping":
                continue
            if kind == "message_start":  # nothing of the reply itself is in it, so after this one it can still start again
                used.update({k: v for k, v in (event["message"].get("usage") or {}).items() if v is not None}, letters=0)
                continue
            if kind == "content_block_start" and event["content_block"].get("type") in ("thinking", "redacted_thinking"):
                thoughts[n] = dict(event["content_block"])
            elif kind == "content_block_delta" and n in thoughts:
                used["letters"] = used.get("letters", 0) + len(event["delta"].get("thinking") or "")
                for name, field in (("thinking_delta", "thinking"), ("signature_delta", "signature")):
                    if event["delta"].get("type") == name:
                        thoughts[n][field] = thoughts[n].get(field, "") + event["delta"].get(field, "")
            elif kind == "content_block_stop" and n in thoughts and (thoughts[n].get("signature") or thoughts[n].get("data")):
                event = dict(event, kept=thoughts[n])
            elif kind == "message_delta":
                event = dict(event, usage=dict({k: v for k, v in used.items() if k != "letters"}, **{k: v for k, v in (event.get("usage") or {}).items() if v is not None}))
            elif kind == "content_block_delta":
                used["letters"] = used.get("letters", 0) + len(event["delta"].get("text") or event["delta"].get("partial_json") or "")
            done = done or kind == "message_stop"
            yield event
            if kind == "message_delta":  # counted
                used.clear()
        if not done:
            raise ModelError("connection", "The connection ended in the middle of a reply.")

    def ask(self, model, system, text, timeout=60, most=200):
        """Without thinking first, or a title would cost as much as an answer."""
        body = {"model": model, "max_tokens": most, "system": system, "messages": [{"role": "user", "content": text}], "thinking": {"type": "disabled"}}
        for attempt in (body, dict({k: v for k, v in body.items() if k != "thinking"}, max_tokens=most + 4000)):
            conn, response = self._open("POST", "/v1/messages", attempt, timeout)
            with contextlib.closing(conn):
                if response.status == 200:
                    return answered(read(response))
                error = self._error(response)
                if error.kind != "invalid_request_error" or attempt is not body:
                    raise error

    def models(self):
        conn, response = self._open("GET", "/v1/models?limit=1000", timeout=20)
        with contextlib.closing(conn):
            if response.status != 200:
                raise self._error(response)
            try:
                return [self._model(m) for m in read(response)["data"]]
            except (KeyError, TypeError, AttributeError):
                raise ModelError("connection", "It answered, but not with a list of models. Is the address right?")

    @staticmethod
    def _model(m):
        can = lambda *path: _look(m.get("capabilities"), *path, "supported")
        out = {"id": m["id"], "name": m.get("display_name") or m.get("name") or m["id"]}
        if window(m):
            out["context"] = window(m)
        if isinstance(m.get("max_tokens"), int) and m["max_tokens"] > 0:
            out["out"] = m["max_tokens"]
        if can("effort"):
            out["efforts"] = [e for e in EFFORTS if can("effort", e)]
        if m.get("capabilities"):
            out.update(adaptive=bool(can("thinking", "types", "adaptive")), thinks=bool(can("thinking")))
        return out


def window(m):
    """How much a model takes in, by the names that different services have for it."""
    return next((m[n] for n in ("max_input_tokens", "context_window", "context_length", "max_model_len") if isinstance(m.get(n), int) and m[n] > 0), None)


def _look(value, *path):
    for name in path:
        value = value.get(name) if isinstance(value, dict) else None
    return value


def version(model):
    """For sorting: the numbers in a model's name."""
    return [int(n) for n in re.findall(r"\d+", re.sub(r"-?\d{4}-?\d{2}-?\d{2}$", "", model))]
