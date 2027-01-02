"""A stand-in for Claude, for tests: an HTTP server that answers like Anthropic's API, and like image/claude/sessions.py, from a script.

A script is a list of replies. A reply is a list of blocks: ("think", text), ("text", text), ("tool", name, input),
or one of ("error", status, type, message), ("cut",) to drop the connection, ("wait", seconds).
others has scripts for subagents, by a word in their task. Their requests are in theirs, not in requests.

Without a script the messages themselves say what it answers: see directions.py.

With strict it's as the real API in what most tests don't need: it wants the right key, refuses what that one refuses
(claude_rules.py), signs reasoning and checks it when it comes back, counts tokens and what is cached, and has the whole list of
models. What comes with an x-session is for image/claude/sessions.py, which has no such rules and tells errors in another way."""

import collections
import contextlib
import datetime
import json
import secrets
import socket
import socketserver
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from tests import claude_rules as rules
    from tests import directions
except ImportError:  # inside a container
    import claude_rules as rules
    import directions

KEY = "sk-ant-stand-in"
TROUBLE = {  # what can be switched on: what it answers to everything
    "overloaded": ("error", 529, "overloaded_error", "Overloaded", {}),
    "too many requests": ("error", 429, "rate_limit_error", "This request would exceed your organization's rate limit of 50 requests per minute. For details, refer to: https://docs.claude.com/en/api/rate-limits.", {"after": 5}),
    # no retry-after, and an error_code: platform.claude.com/docs/en/api/rate-limits
    "spending limit reached": ("error", 429, "rate_limit_error", "You have reached your API usage limits: your organization has crossed its monthly API usage threshold, set based on your organization's API tier. "
                               "You will regain access on 2027-02-01 at 00:00 UTC.", {"code": "enforced_spend_limit_reached"}),
    "no credit": ("error", 400, "invalid_request_error", "Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.", {}),
    "key revoked": ("error", 401, "authentication_error", "invalid x-api-key", {}),
    "broken": ("error", 500, "api_error", "Internal server error", {}),
    "gateway page": ("page", 502),
    "service down": ("down",)}


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, address):
        if not isinstance(sys.exception(), OSError):  # whoever asked didn't wait for the answer
            socketserver.BaseServer.handle_error(self, request, address)


class OnSocket(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    handle_error = Server.handle_error

    def __init__(self, *args):
        self.open = set()
        super().__init__(*args)

    def process_request(self, request, address):
        self.open.add(request)
        super().process_request(request, address)

    def shutdown_request(self, request):
        self.open.discard(request)
        super().shutdown_request(request)

    def server_close(self):
        """Its container was stopped: replies that are on their way break off."""
        super().server_close()
        for request in list(self.open):
            with contextlib.suppress(OSError):
                request.shutdown(socket.SHUT_RDWR)


class FakeClaude:
    def __init__(self, port=0, pace=0.0, strict=False):
        self.script, self.requests, self.stops, self.titles, self.pace, self.usage = [], [], [], [], pace, {"input_tokens": 1000}
        self.lock, self.stopped, self.others, self.theirs = threading.Lock(), collections.defaultdict(threading.Event), {}, []
        self.pages, self.reads = [], []  # answers about web pages, and what was asked: (name of the model, system, text)
        self.models = list(rules.KNOWN) if strict else ["claude-opus-5-6", "claude-sonnet-5-6"]
        self.plan = None     # the limits of your plan
        self.strict, self.key, self.cache, self.refused = strict, KEY, rules.Cache(), []  # refused: what was wrong in requests
        self.echoes = strict  # does it repeat a message without directions? Most tests look for their own words, and want them once
        self.trouble = None  # one of TROUBLE, or another block that answers everything
        self.switches = {name: (lambda name=name: self.wrong(TROUBLE[name]), lambda: self.wrong(None)) for name in TROUBLE}
        self.switches["slow"] = (lambda: setattr(self, "pace", 0.3), lambda: setattr(self, "pace", pace))
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def json(self, status, data, **more):
                raw = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                for name, value in {**self.told(), **more}.items():
                    self.send_header(name, str(value))
                self.end_headers()
                self.wfile.write(raw)

            def told(self):
                """The headers that every answer has."""
                if self.inside:
                    return {}
                soon = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
                out = {"request-id": self.id, "anthropic-organization-id": "00000000-0000-4000-8000-000000000000"}
                for name, most in (("requests", 50), ("tokens", 90000), ("input-tokens", 80000), ("output-tokens", 10000)):
                    left = 0 if fake.trouble == TROUBLE["too many requests"] else most * 9 // 10
                    out.update({"anthropic-ratelimit-%s-limit" % name: most, "anthropic-ratelimit-%s-remaining" % name: left, "anthropic-ratelimit-%s-reset" % name: soon})
                return out

            def refuse(self, status, kind, message, options=()):
                options = dict(options or {})
                error = {"type": kind, "message": message}
                if options.get("code"):
                    error["details"] = {"error_code": options["code"]}
                body = {"type": "error", "error": error}
                self.json(status, body if self.inside else dict(body, request_id=self.id), **({"retry-after": options["after"]} if options.get("after") else {}))

            def begin(self):
                """Returns whether this request was answered already, because something is switched on or isn't as it should be."""
                self.chat = self.headers.get("x-session") or self.headers.get("x-claude-code-session-id")
                self.inside = bool(self.headers.get("x-session") or self.headers.get("x-qubane")) or self.server is not fake.server
                self.id = "req_011C" + secrets.token_hex(10)
                body = None
                if self.command == "POST":
                    body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                self.body = body
                wrong = fake.trouble
                if wrong and not (self.inside and self.path.endswith("/interrupt")):
                    if wrong[0] == "wait":
                        time.sleep(wrong[1])
                    elif not self.inside or wrong[0] in ("down", "page"):
                        fake.requests.append({"path": self.path, "body": body, "headers": {k.lower(): v for k, v in self.headers.items()}, "answer": wrong[:3]})
                        self.fail(wrong)
                        return True
                if fake.strict and not self.inside:
                    try:
                        if self.path.partition("?")[0] not in ("/v1/messages", "/v1/models"):
                            raise rules.Refused("Not found", 404, "not_found_error")
                        rules.check(body, {k.lower(): v for k, v in self.headers.items()}, fake.key)
                    except rules.Refused as e:
                        fake.refused.append(str(e))
                        fake.requests.append({"path": self.path, "body": body, "headers": {k.lower(): v for k, v in self.headers.items()}, "answer": (e.status, str(e))})
                        self.refuse(e.status, e.kind, str(e))
                        return True
                return False

            def fail(self, wrong):
                if wrong[0] == "down":  # nothing answers
                    self.close_connection = True
                    return self.connection.close()
                if wrong[0] == "page":  # what stands in front of the service answers, with a page
                    raw = b"<html><head><title>502 Bad Gateway</title></head><body><center><h1>502 Bad Gateway</h1></center><hr><center>cloudflare</center></body></html>"
                    self.send_response(wrong[1])
                    self.send_header("content-type", "text/html")
                    self.send_header("content-length", str(len(raw)))
                    self.end_headers()
                    return self.wfile.write(raw)
                self.refuse(*wrong[1:])

            def do_GET(self):
                if self.begin():
                    return
                if self.path.endswith("/usage"):
                    return self.json(200, fake.plan) if fake.plan else self.json(404, {"type": "error", "error": {"type": "not_found_error", "message": "no"}})
                if self.inside and self.path == "/models":
                    return self.json(200, {"models": [{"value": value, "resolvedModel": model, "displayName": value.title(), "supportsEffort": True, "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"]}
                                                      for value, model in (("default", "claude-opus-5-6"), ("opus", "claude-opus-5-6"), ("fable", "claude-fable-5-2"), ("sonnet", "claude-sonnet-5-6"), ("haiku", "claude-haiku-5-5"))]})
                if self.inside and self.path.endswith("/chats"):
                    return self.json(200, {"chats": []})
                if fake.strict:
                    data = [rules.KNOWN[m][0] for m in fake.models]
                    return self.json(200, {"data": data, "has_more": False, "first_id": data[0]["id"], "last_id": data[-1]["id"]})
                self.json(200, {"data": [{"id": m, "display_name": "Claude %s %s.%s" % (m.split("-")[1].title(), *m.split("-")[2:4])} for m in fake.models]})

            def do_POST(self):
                if self.begin():
                    return
                body = self.body
                if not body and self.path.endswith("/messages"):  # Qubane looks whether there is this
                    return self.refuse(400, "invalid_request_error", "messages: Field required")
                if self.inside and self.path.endswith("/forget"):
                    return self.json(200, {"used": []})
                if self.path.endswith("/interrupt"):
                    fake.stops.append(self.chat)
                    fake.stopped[self.chat].set()
                    return self.json(200, {"stopped": 1})
                if not body.get("tools") and self.headers.get("x-qubane") not in ("chat", "summary") and "title" in json.dumps(body.get("system", "")).lower():
                    fake.titles.append(body)
                    if self.inside and fake.trouble:  # as sessions.py answers a question that didn't work
                        return self.refuse(502, "api_error", "Claude Code failed: " + fake.trouble[3])
                    text = "A fitting title"
                    if not body.get("stream"):
                        return self.json(200, {"id": "m", "type": "message", "role": "assistant", "model": body["model"], "content": [{"type": "text", "text": text}],
                                               "stop_reason": "end_turn", "stop_sequence": None, "usage": {"input_tokens": 5, "output_tokens": 5}})
                    return self.stream(body, [("text", text)])
                if "You read one web page" in json.dumps(body.get("system", "")):
                    fake.reads.append((body["model"], body["system"], body["messages"][0]["content"]))
                    answer = fake.pages.pop(0) if fake.pages else "It costs 42 euros."
                    if answer is None:
                        return self.json(502, {"type": "error", "error": {"type": "api_error", "message": "Claude Code failed: no"}})
                    if body.get("stream"):  # Claude Code asks it like this
                        return self.stream(body, [("text", answer)])
                    return self.json(200, {"type": "message", "role": "assistant", "content": [{"type": "text", "text": answer}], "stop_reason": "end_turn", "usage": {"input_tokens": 9000, "output_tokens": 20}})
                first = json.dumps(body["messages"][0]) if "You are a subagent" in json.dumps(body.get("system", "")) else ""
                script, seen = next(((s, fake.theirs) for word, s in fake.others.items() if word in first), (fake.script, fake.requests))
                with fake.lock:
                    seen.append({"body": body, "headers": {k.lower(): v for k, v in self.headers.items()}})
                    scripted = bool(script)
                    reply = script.pop(0) if script else directions.reply(turns(body["messages"]))
                    if not scripted and not fake.echoes and str(reply[0][1:]).startswith("('You said: "):
                        reply = [("text", "Done.")]
                fake.stopped[self.chat].clear()
                if self.inside and fake.trouble and fake.trouble[0] == "error":
                    reply, scripted = [fake.trouble], False
                while reply and reply[0][0] == "wait" and any(b[0] == "error" for b in reply):  # it takes that long until it refuses
                    fake.stopped[self.chat].wait(reply[0][1])
                    reply = reply[1:]
                if reply and reply[0][0] == "error" and (scripted or not self.inside):
                    return self.refuse(*reply[0][1:])
                self.stream(body, reply, seen)

            def send(self, kind, **data):
                self.wfile.write(("event: %s\ndata: %s\n\n" % (kind, json.dumps(dict(data, type=kind)))).encode())
                self.wfile.flush()

            def stream(self, body, reply, seen=None):
                stopped = fake.stopped[self.chat]
                counted = fake.strict and not self.inside
                usage = dict(fake.cache.use(body, time.time()), service_tier="standard") if counted else fake.usage
                start = {"id": "msg_" + ("01" + secrets.token_hex(11) if counted else "%d_%d" % (len(fake.requests), len(fake.titles))), "type": "message", "role": "assistant", "model": body["model"], "content": [],
                         "stop_reason": None, "stop_sequence": None, "usage": dict(usage, output_tokens=1)}
                self.send_response(200)
                self.send_header("content-type", "text/event-stream; charset=utf-8")
                self.send_header("cache-control", "no-cache")
                self.send_header("connection", "close")
                for name, value in self.told().items():
                    self.send_header(name, str(value))
                self.end_headers()
                self.close_connection = True
                try:
                    self.send("message_start", message=start)
                    if counted:
                        self.send("ping")
                    for kind, data in self.events(body, reply, usage, stopped, "s%d" % len(fake.theirs) if seen is fake.theirs else len(fake.requests)):
                        if kind == "wait":
                            end = time.time() + data["seconds"]
                            while time.time() < end and not stopped.wait(min(5, max(0, end - time.time()))):
                                self.send("ping")
                        elif kind == "cut":
                            return self.connection.close()
                        else:
                            self.send(kind, **data)
                            if fake.pace and kind == "content_block_delta":
                                time.sleep(fake.pace)
                except OSError:
                    pass

            def events(self, body, reply, usage, stopped, number):
                """What comes after message_start. Two of them aren't events: wait and cut."""
                prefix = "mcp__work__" if any(t["name"].startswith("mcp__work__") for t in body.get("tools") or []) else ""
                counted = fake.strict and not self.inside
                n, stop, more, letters, room = 0, "end_turn", {}, 0, body["max_tokens"] * 4 if counted else 1e9
                hidden = counted and (body.get("thinking") or {}).get("display") != "summarized"  # then only the signature comes
                said = dict(body, messages=body["messages"] + [{"role": "assistant", "content": []}])  # with this reply so far, which signatures are for
                for block in reply:
                    kind, data = block[0], {}
                    if kind == "wait":
                        yield "wait", {"seconds": block[1]}
                        continue
                    if kind in ("error-in-reply", "break", "error"):
                        name, text = ("overloaded_error", block[1]) if kind == "break" else (block[2], block[3]) if kind == "error" else ("api_error", block[1])
                        yield "error", {"error": {"type": name, "message": text}}
                        return
                    if kind == "cut":
                        yield "cut", {}
                        return
                    if kind == "limit":
                        stop = "max_tokens" if not self.inside else stop  # Claude Code goes on by itself
                        break
                    if kind == "refuse":
                        if self.inside:  # as sessions.py passes on what the real one says: test_a_refusal in test_sessions
                            yield "error", {"error": {"type": "refusal", "message": "API Error: Opus 5.6's safeguards flagged this message. Our intentionally broad safeguards allow us to deliver more capabilities faster, but can sometimes flag legitimate cybersecurity work.\n\nDetails: `[%s]`" % (block[1] or "cyber")}}
                            return
                        stop, more = "refusal", {"stop_details": {"type": "refusal", "category": block[1] or None, "explanation": "This request was declined because it could enable harm." if block[1] else None}}
                        break
                    if kind == "redacted":
                        if self.inside:
                            continue
                        data = {"type": "redacted_thinking", "data": rules.sign(body["model"], rules.before(said))}
                        yield "content_block_start", {"index": n, "content_block": data}
                        yield "content_block_stop", {"index": n}
                    else:
                        if kind == "tool":
                            stop = "tool_use"
                            data = {"type": "tool_use", "id": "toolu_01" + secrets.token_hex(11) if counted else "toolu_%s_%d" % (number, n), "name": prefix + block[1], "input": {}}
                            raw, field, name = json.dumps(block[2]), "partial_json", "input_json_delta"
                        elif kind in ("think", "update"):
                            data, raw, field, name = {"type": "thinking", "thinking": "", "signature": ""}, "" if hidden else block[1], "thinking", "thinking_delta"
                        else:
                            data, raw, field, name = {"type": "text", "text": ""}, block[1], "text", "text_delta"
                        yield "content_block_start", {"index": n, "content_block": data}
                        step, over = 40 if kind == "tool" else 12, letters + len(raw) > room
                        raw = raw[:int(max(0, room - letters))]
                        letters += len(raw)
                        for piece in [raw[i:i + step] for i in range(0, len(raw), step)] or [""] * (kind != "text"):
                            if stopped.is_set():
                                break
                            yield "content_block_delta", {"index": n, "delta": {"type": name, field: piece}}
                        if over:  # its last block isn't whole then
                            stop = "max_tokens"
                        if kind in ("think", "update") and not over:
                            data = {"type": "thinking", "thinking": raw, "signature": rules.sign(body["model"], rules.before(said), raw, b"narration" if kind == "update" else b"thinking") if counted or kind == "update" else "c2ln"}
                            yield "content_block_delta", {"index": n, "delta": {"type": "signature_delta", "signature": data["signature"]}}
                        elif kind == "text":
                            data = {"type": "text", "text": raw}
                        elif kind == "tool":
                            data = dict(data, input=block[2])
                        yield "content_block_stop", {"index": n}
                        if over:
                            break
                    said["messages"][-1]["content"].append(data)
                    n += 1
                    if stopped.is_set():
                        break
                usage = dict({k: v for k, v in usage.items() if k != "service_tier"}, output_tokens=letters // 4 + 1 if counted else 20)
                yield "message_delta", {"delta": dict({"stop_reason": stop, "stop_sequence": None}, **more), "usage": usage}
                yield "message_stop", {}
        self.handler = Handler
        self.server = Server(("127.0.0.1", port), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def wrong(self, trouble):
        self.trouble = trouble

    def on_socket(self, path):
        """Listen on a socket as well, like image/claude/sessions.py. Returns the server, for its shutdown() and server_close()."""
        server = OnSocket(path, self.handler)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        return server

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def last(self, n=-1):
        """The newest message of a request, as text."""
        c = self.requests[n]["body"]["messages"][-1]["content"]
        return c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)


def turns(messages):
    """A conversation, as directions.py wants it."""
    out = []
    for m in messages:
        if m["role"] == "assistant":
            out.append(("assistant", ""))
            continue
        for b in rules.blocks(m["content"]):
            if b["type"] in ("text", "tool_result"):
                out.append(("user", b["text"]) if b["type"] == "text" else ("result", json.dumps(b.get("content", ""), ensure_ascii=False)))
    return out


if __name__ == "__main__":  # inside a container: python fake_claude.py script.json seen.jsonl
    fake = FakeClaude(9911)
    print("ready", flush=True)
    told = 0
    fake.script[:] = json.load(open(sys.argv[1]))
    while True:
        with fake.lock:
            for r in fake.requests[told:]:
                with open(sys.argv[2], "a") as f:
                    f.write(json.dumps(r) + "\n")
            told = len(fake.requests)
        time.sleep(0.1)
