"""Services that only have OpenAI's older API, Chat Completions: a stand-in that is as strict as the strictest of them."""

import http.client
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from qubane import completions, llm, windows
from qubane.llm import Anthropic, ModelError
from qubane.openai import OpenAI
from tests import test_chat

RED = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="


class Service:
    def __init__(self, base="/v1"):
        self.script, self.requests, self.refuse, self.paths = [], [], {}, []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def json(self, status, data):
                raw = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                fake.paths.append(self.path)
                self.json(200, {"data": [{"id": "llama", "context_length": 32000}]}) if self.path == base + "/models" else self.json(404, {})

            def do_POST(self):
                fake.paths.append(self.path)
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                if self.path != base + "/chat/completions":
                    return self.json(404, {"error": "Unexpected endpoint"})
                if not body:
                    return self.json(400, {"error": {"message": "model is required"}})
                for word, said in fake.refuse.items():
                    if word in json.dumps(body):
                        return self.json(400, {"error": {"message": said}})
                open_calls = []
                for m in body["messages"]:  # every call has its result right behind it
                    assert not open_calls or m["role"] == "tool", m
                    if m["role"] == "tool":
                        assert isinstance(m["content"], str)
                        open_calls.remove(m["tool_call_id"])
                    open_calls += [c["id"] for c in m.get("tool_calls", ())]
                assert not open_calls
                if not body.get("tools"):
                    return self.stream([{"content": "A title"}], "stop")
                fake.requests.append(body)
                deltas = fake.script.pop(0) if fake.script else [{"content": "Done."}]
                self.stream(deltas, "tool_calls" if any("tool_calls" in d for d in deltas) else "stop")

            def stream(self, deltas, why):
                self.send_response(200)
                self.end_headers()
                for d in deltas:
                    if d == "cut":
                        return
                    self.line({"choices": [{"index": 0, "delta": d, "finish_reason": None}]} if "error" not in d else d)
                self.line({"choices": [{"index": 0, "delta": {}, "finish_reason": why}]})
                self.line({"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 50, "prompt_tokens_details": {"cached_tokens": 600}}})
                self.wfile.write(b"data: [DONE]\n\n")

            def line(self, data):
                self.wfile.write(b"data: " + json.dumps(data).encode() + b"\n\n")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def call(name, arguments, n=0, **more):
    return {"tool_calls": [dict({"index": n, "id": "call_0", "type": "function", "function": {"name": name, "arguments": arguments}}, **more)]}


class OnThePage(test_chat.Web):
    def add(self, base="/v1", given=""):
        self.old = Service(base)
        self.addCleanup(self.old.close)
        status, state, _ = self.ask("POST", "/api/services", {"kind": "openai", "name": self.old.url, "url": self.old.url + given, "key": ""})
        self.assertEqual(status, 200, state)
        sid = next(link["id"] for link in state["links"] if link["name"] == self.old.url)
        self.engine.edit(self.cid, model=sid + ":llama")
        return self.app.links.all[sid]

    def say_to(self, text, *script, **more):
        self.old.script[:] = script
        self.run_.send(text, **more)
        self.wait()

    def test_a_chat(self):
        link = self.add()
        self.box.read_file = lambda cid, path: __import__("base64").b64decode(RED)
        self.say_to("Look", [{"role": "assistant", "content": ""}, {"reasoning_content": "I should "}, {"reasoning_content": "look."}, {"content": "Both."}, call("read", '{"path": "/work'), {"tool_calls": [{"index": 0, "function": {"arguments": 'space/a.png"}'}}]},
                             call("read", '{"path": "/workspace/b.png"}', 1, extra_content={"google": {"thought_signature": "sig"}})], [call("read", '{"path": "/workspace/c.png"}')], [{"content": "Red."}])
        self.assertEqual([k for k, _ in self.kinds()], ["user", "reasoning", "text", "tool", "tool", "tool", "text"])
        second = self.old.requests[1]["messages"]
        self.assertEqual([m["role"] for m in second], ["system", "user", "assistant", "tool", "tool", "user"])
        self.assertIsInstance(second[1]["content"], str)
        self.assertEqual((second[2]["reasoning_content"], second[2]["content"]), ("I should look.", "Both."))
        self.assertEqual(json.loads(second[2]["tool_calls"][0]["function"]["arguments"]), {"path": "/workspace/a.png"})
        self.assertEqual([c.get("extra_content") for c in second[2]["tool_calls"]], [None, {"google": {"thought_signature": "sig"}}])
        self.assertEqual(json.dumps(second[5]).count(RED), 2)
        self.assertEqual(self.engine.chat_info(self.box.chat(self.cid))["tokens"], 1050)
        self.assertEqual(link.limits("llama")["context"], 32000)
        self.assertLessEqual(sum(p.endswith("/responses") for p in self.old.paths), 3)  # when it was added, and before the first reply and title

    def test_what_it_does_not_take(self):
        self.add()
        self.old.refuse = {"reasoning_effort": "unknown field reasoning_effort", "stream_options": "unknown field: stream_options", "image_url": "image input is not supported"}
        self.say_to("Look", [{"content": "I can't see it."}], images=[{"type": "image/png", "data": RED}])
        self.assertEqual((self.items("error"), self.items("text")[-1]["text"]), ([], "I can't see it."))
        self.assertIn("can't see pictures", json.dumps(self.old.requests[-1]))
        self.old.refuse = {"tools": "llama does not support tools"}
        self.say_to("And?")
        self.assertIn("does not support tools", self.items("error")[-1]["text"])

    def test_addresses(self):
        for base, given in (("/v1", "/v1/"), ("/v1", ""), ("/v1beta/openai", "/v1beta/openai/"), ("/api/paas/v4", "/api/paas/v4"), ("/openai/v1", "/openai")):
            self.add(base, given)
            self.say_to("Hi", [{"content": "Hello"}])
            self.assertEqual((self.kinds()[-1][0], self.items("text")[-1]["text"]), ("text", "Hello"), base)

    def test_a_server_on_windows(self):
        """It only listens on Windows' own localhost. In WSL, that address is another one."""
        fake = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_powershell.py")
        real, near = http.client.HTTPConnection.connect, []

        def connect(conn):  # nothing listens in Linux itself, except Qubane's own page
            if conn.port == self.app.port:
                return real(conn)
            near.append(conn.port)
            raise ConnectionRefusedError(111, "Connection refused")
        with mock.patch.object(http.client.HTTPConnection, "connect", connect), mock.patch.multiple(windows, PROGRAMS=([sys.executable, fake],), here=lambda: True):
            self.add()
            self.assertIn(self.old.server.server_address[1], near)
            self.say_to("Hi", [{"content": "Hello"}], [])
            self.assertEqual(self.items("text")[-1]["text"], "Hello")
            status, said, _ = self.ask("POST", "/api/services", {"kind": "openai", "name": "", "url": "localhost:9", "key": ""})
            self.assertIn("nor on Windows", said["error"])
        if windows.spare:
            windows.end(windows.spare)

    def test_how_much_it_holds(self):
        self.old = Service()
        self.addCleanup(self.old.close)
        with mock.patch.object(OpenAI, "models", lambda link: [{"id": "llama", "name": "Llama"}, {"id": "gpt-6", "name": "x"}, {"id": "big", "name": "y", "context": 500000}]):
            state = self.ask("POST", "/api/services", {"kind": "openai", "name": "A", "url": self.old.url, "key": ""})[1]
            sid = next(link["id"] for link in state["links"] if link["name"] == "A")
            have = lambda state: {m["id"].split(":")[1]: m.get("context") for m in state["models"] if m["link"] == sid}
            self.assertEqual(have(state), {"llama": 128000, "gpt-6": None, "big": 500000})
            self.assertEqual(self.ask("POST", "/api/services/" + sid, {"kind": "openai", "name": "A", "url": self.old.url, "key": "", "context": 5})[0], 400)
            state = self.ask("POST", "/api/services/" + sid, {"kind": "openai", "name": "A", "url": self.old.url, "key": "", "context": 32000})[1]
            self.assertEqual(set(have(state).values()), {32000})
            self.assertEqual(self.app.links.room(sid + ":llama"), 32000)

    def test_removing_it(self):
        """Nothing keeps pointing at it."""
        link = self.add()
        self.say_to("Hi", [{"content": "Hello"}])
        self.settings.save({"model": link.id + ":llama", "agent_models": [link.id + ":llama"], "web_model": link.id + ":llama"})
        self.assertEqual(self.ask("DELETE", "/api/links/" + link.id)[0], 200)
        self.assertEqual((self.settings.agent_models, self.settings.web_model), ([""], ""))
        self.say_to("Hi")
        self.assertIn("was removed. Choose another model", self.items("error")[-1]["text"])

    def test_neither(self):
        self.old = Service("/v1")
        self.addCleanup(self.old.close)
        self.old.server.RequestHandlerClass.do_POST = lambda h: (h.rfile.read(int(h.headers["content-length"])), h.json(404, {}))
        status, said, _ = self.ask("POST", "/api/services", {"kind": "openai", "name": "", "url": self.old.url, "key": ""})
        self.assertEqual(status, 502)
        self.assertIn("neither", json.dumps(said))


for name in dir(test_chat.Web):  # those that Web has itself, not again
    if name.startswith("test_") and name not in vars(OnThePage):
        setattr(OnThePage, name, None)


class Odd(unittest.TestCase):
    """Services that don't keep to the rules, or aren't ready yet."""

    def service(self, answer, kind=OpenAI, old=None):
        """answer(handler, body): what it does with each request."""
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                self.path = self.path.removeprefix("/v1")
                answer(self, body)

            def json(self, status, data):
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            def says(self, *events, start=b"data: "):
                self.send_response(200)
                self.end_headers()
                for e in events or ({"choices": [{"delta": {"content": "Hello"}}]}, {"choices": [{"delta": {}, "finish_reason": "stop"}]}, b"[DONE]"):
                    self.wfile.write(start + (e if isinstance(e, bytes) else json.dumps(e).encode()) + b"\n\n")
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        link = kind(types.SimpleNamespace(data=tempfile.gettempdir()), {"id": "other-abcdef", "name": "Mine", "kind": kind.kind, "url": "http://127.0.0.1:%d" % server.server_address[1], "key": "key"})
        link.waits, link.old = (0.05, 0.05), old
        return link

    def ask(self, link):
        body = {"model": "m", "system": "s", "max_tokens": 1000, "messages": [{"role": "user", "content": [{"type": "text", "text": "Hi"}]}], "tools": [], "thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}, "by": "x"}
        return "".join(e["delta"].get("text", "") for e in link.stream(body, "s") if e["type"] == "content_block_delta")

    def fails(self, link):
        with self.assertRaises(ModelError) as e:
            self.ask(link)
        return e.exception

    def test_one_that_is_still_loading(self):
        """It says 503 to everything at first. What it has only shows when it's ready."""
        for loading in (1, 2, 3):  # it can be ready at any of the requests
            seen = []

            def answer(h, body):
                seen.append(h.path)
                if len(seen) <= loading:
                    return h.json(503, {"error": {"message": "Loading model", "code": 503}})
                h.says() if h.path == "/chat/completions" else h.json(404, {"error": "Unexpected endpoint"})
            link = self.service(answer)
            self.assertEqual((self.ask(link), self.ask(link)), ("Hello", "Hello"), loading)
            self.assertEqual((link.old, seen[-2:]), (True, ["/chat/completions"] * 2))

    def test_two_chats_find_out_together_what_it_has(self):
        both = threading.Barrier(2)

        def answer(h, body):
            if h.path == "/chat/completions":
                return h.says()
            if body:
                time.sleep(0.3 * both.wait(5))  # one hears of it after the other one has drawn its conclusions
            h.json(404, {"error": "Unexpected endpoint"})
        link, got = self.service(answer, old=False), []

        def one():
            try:
                got.append(self.ask(link))
            except ModelError as e:
                got.append(str(e))
        threads = [threading.Thread(target=one) for _ in range(2)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(got, ["Hello", "Hello"])

    def test_no_responses_and_no_clear_word_about_it(self):
        """Many services answer 403 or something else for what they don't have. Chat Completions works there all the same."""
        page = lambda h: (h.send_response(200), h.send_header("content-type", "text/html"), h.end_headers(), h.wfile.write(b"<html>Welcome</html>"))
        for name, no in (("403", lambda h, body: h.json(403, {"error": {"message": "Forbidden"}})), ("500", lambda h, body: h.json(500, {"error": {"message": "not implemented"}})),
                         ("400", lambda h, body: h.json(400, {"error": {"message": "Unknown endpoint"}})), ("a page", lambda h, body: page(h)), ("410", lambda h, body: h.json(410, {})),
                         ("Cloudflare", lambda h, body: (h.send_response(403), h.send_header("content-type", "text/html"), h.end_headers(), h.wfile.write(b"<!DOCTYPE html><title>Attention Required! | Cloudflare</title>")))):
            with self.subTest(name):
                seen = []

                def answer(h, body):
                    seen.append(h.path)
                    h.says() if h.path == "/chat/completions" and body else no(h, body)
                link = self.service(answer)
                self.assertEqual((self.ask(link), self.ask(link)), ("Hello", "Hello"))
                self.assertEqual((seen[-2:], seen.count("/chat/completions")), (["/chat/completions"] * 2, 2))

    def test_refused_in_both_ways(self):
        """The error is the one that says something, and it's looked at again the next time."""
        for theirs, status, said in ((404, 403, "No access to m"), (403, 403, "No chat"), (404, 400, "No access to m")):
            seen = []

            def answer(h, body):
                seen.append(h.path)
                if h.path == "/chat/completions":
                    return h.json(theirs, {"error": {"message": "No chat"}})
                h.json(status, {"error": {"message": "No access to m"}})
            link = self.service(answer)
            for _ in range(2):
                self.assertIn(said, str(self.fails(link)))
                self.assertLess(len(seen), 12)
            self.assertIn("/responses", seen[-4:])

    def test_one_with_responses_stays_there(self):
        """A refusal later, such as for one model, doesn't change what it has."""
        def answer(h, body):
            if body.get("model") == "m" or not body:
                return h.says({"type": "response.output_item.done", "output_index": 0, "item": {"type": "message", "content": [{"type": "output_text", "text": "Hello"}]}}, {"type": "response.completed", "response": {}})
            h.json(403, {"error": {"message": "Not for you"}})
        link = self.service(answer)
        self.assertEqual(self.ask(link), "Hello")
        body = {"model": "other", "system": "s", "messages": [{"role": "user", "content": [{"type": "text", "text": "Hi"}]}], "output_config": {"effort": "high"}}
        with self.assertRaisesRegex(ModelError, "Not for you"):
            list(link.stream(body, "s"))
        self.assertEqual((link.old, self.ask(link)), (False, "Hello"))

    def test_what_it_has_is_asked_once(self):
        """Also when it answers the empty question with an error of its own."""
        empty = []

        def answer(h, body):
            if not body:
                empty.append(1)
                return h.json(500, {"error": "no model"})
            h.says({"type": "response.output_item.done", "output_index": 0, "item": {"type": "message", "content": [{"type": "output_text", "text": "Hello"}]}}, {"type": "response.completed", "response": {}})
        link = self.service(answer)
        self.assertEqual([self.ask(link) for _ in range(3)], ["Hello"] * 3)
        self.assertEqual(len(empty), 1)

    def test_an_error_that_breaks_off(self):
        def answer(h, body):
            h.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            h.wfile.write(b"HTTP/1.1 503 Busy\r\nTransfer-Encoding: chunked\r\n\r\n50\r\n{\"err")
        for kind in (OpenAI, Anthropic):
            e = self.fails(self.service(answer, kind, old=False))
            self.assertEqual((e.kind, "broke" in str(e)), ("connection", True), e)

    def test_an_error_that_never_ends(self):
        """Then it isn't asked again: each time would take as long."""
        asked, end = [], threading.Event()
        self.addCleanup(end.set)

        def answer(h, body):
            asked.append(1)
            h.wfile.write(b"HTTP/1.1 503 Busy\r\nContent-Length: 500\r\n\r\nx")
            end.wait(10)
        link = self.service(answer, old=False)
        with mock.patch.object(link, "_open", lambda *a, real=link._open, **k: real(*a, **dict(k, timeout=0.3))):
            e = self.fails(link)
        self.assertEqual((e.kind, str(e), len(asked)), ("connection", llm.LATE, 1))

    def test_what_is_not_understood(self):
        for kind, old, event in ((OpenAI, True, {"choices": [None]}), (OpenAI, False, {"type": "response.output_item.added", "output_index": 0}), (Anthropic, None, {"type": "content_block_start", "index": 0})):
            with self.assertLogs("qubane"):
                e = self.fails(self.service(lambda h, body: h.says(event), kind, old))
            self.assertEqual((e.kind, "can't be understood" in str(e)), ("connection", True), e)

    def test_numbers_as_codes_in_the_middle(self):
        for code, kind in ((500, "api_error"), ("503", "overloaded_error"), (429, "rate_limit_error"), (400, "invalid_request_error")):
            link = self.service(lambda h, body: h.says({"error": {"message": "It broke", "code": code}}), old=True)
            link.waits = ()
            self.assertEqual(self.fails(link).kind, kind, code)

    def test_a_line_without_an_end(self):
        class Endless:
            def readline(self, most=-1):
                assert most > 0, "all of it would be kept in memory"
                return b"data: ".ljust(most, b"x")
        with self.assertRaisesRegex(ModelError, "too long"):
            list(llm.events(Endless()))

    def test_the_end_with_the_connection_left_open(self):
        end = threading.Event()
        self.addCleanup(end.set)
        for start in (b"data: ", b"data:"):  # both are allowed
            def answer(h, body):
                h.says(start=start)
                end.wait(10)
            began = time.time()
            self.assertEqual(self.ask(self.service(answer, old=True)), "Hello")
            self.assertLess(time.time() - began, 3)


class OnWindows(unittest.TestCase):
    """The programs that lead to Windows' own localhost."""

    def setUp(self):
        fake, self.made, start = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_powershell.py"), [], windows.start

        def counted():
            self.made.append(start())
            return self.made[-1]
        for patch in (mock.patch.multiple(windows, PROGRAMS=([sys.executable, fake],), here=lambda: True, start=counted, spare=None),
                      mock.patch.object(http.client.HTTPConnection, "connect", side_effect=ConnectionRefusedError(111, "Connection refused"))):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.tidy)
        self.before = set(threading.enumerate())
        self.server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(self.server.close)
        self.url = "http://127.0.0.1:%d/" % self.server.getsockname()[1]

    def tidy(self):
        for t in set(threading.enumerate()) - self.before:
            if isinstance(t, threading.Timer):
                t.cancel()
        for p in self.made:
            windows.end(p)

    def left(self, processes, threads):
        """Is no more than this left after a moment?"""
        end = time.time() + 3
        while True:
            have = sum(p.poll() is None for p in self.made), len(set(threading.enumerate()) - self.before)
            if have[0] <= processes and have[1] <= threads or time.time() > end:
                return self.assertTrue(have[0] <= processes and have[1] <= threads, (have, threading.enumerate()))
            time.sleep(0.02)

    def test_requests_that_are_given_up(self):
        """The server takes the connection, but reads nothing, so the request gets stuck on the way."""
        for _ in range(2):
            with self.assertRaises(ModelError):
                llm.ask(self.url, "POST", {}, b"x" * (4 << 20), timeout=0.3)
        self.left(1, 2)  # the next one that waits, and what ends it after a while

    def test_many_requests(self):
        def serve():
            while True:
                try:
                    c = self.server.accept()[0]
                except OSError:
                    return
                with c:
                    c.recv(65536)
                    c.sendall(b"HTTP/1.0 200 OK\r\ncontent-length: 2\r\n\r\n{}")
        threading.Thread(target=serve, daemon=True).start()
        for _ in range(6):
            conn, response = llm.ask(self.url, "GET", {})
            self.assertEqual(response.read(), b"{}")
            conn.close()
        self.left(1, 3)


class Replies(unittest.TestCase):
    def read(self, *deltas, why="stop"):
        lines = [b"data: " + json.dumps(d if "error" in d else {"choices": [{"delta": d}]}).encode() + b"\n" for d in deltas] + ([b"data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": why}]}).encode() + b"\n"] if why else []) + [b""]
        response = type("R", (), {"readline": lambda self, most: lines.pop(0)})()
        out, stop = [], None
        for e in completions.told(response, lambda error: ModelError("api_error", error["message"])):
            if e["type"] == "content_block_start":
                out.append([e["content_block"]["type"], ""])
            elif e["type"] == "content_block_delta":
                out[e["index"]][1] += next(v for k, v in e["delta"].items() if k != "type")
            elif e["type"] == "message_delta":
                stop = e["delta"]["stop_reason"]
        return out, stop

    def test_two_calls_whose_arguments_come_in_turns(self):
        call = lambda n, **more: {"tool_calls": [dict({"index": n}, **more)]}
        out, stop = self.read(call(0, id="a", function={"name": "shell", "arguments": ""}), call(1, id="b", function={"name": "read", "arguments": ""}),
                              call(0, function={"arguments": '{"command": "ls"}'}), call(1, function={"arguments": '{"path": "/x"}'}), why="tool_calls")
        self.assertEqual((out, stop), ([["tool_use", '{"command": "ls"}'], ["tool_use", '{"path": "/x"}']], "tool_use"))

    def test_reasoning_in_the_text(self):
        whole = "<think>\nLet me see. a < b</think>\n\nThe <think> tag is nice."
        for size in (1, 2, 5, 9, 200):
            self.assertEqual(self.read(*[{"content": whole[i:i + size]} for i in range(0, len(whole), size)])[0], [["thinking", "Let me see. a < b"], ["text", "The <think> tag is nice."]], size)
        self.assertEqual(self.read({"content": "<b>hi</b>"})[0], [["text", "<b>hi</b>"]])
        self.assertEqual(self.read({"content": "<thi"})[0], [["text", "<thi"]])
        self.assertEqual(self.read({"content": "<think>cut off"}, why="length"), ([["thinking", "cut off"]], "max_tokens"))

    def test_ends(self):
        self.assertEqual(self.read({"content": "x"}, why="content_filter")[1], "refusal")
        self.assertEqual(self.read(call("shell", {"command": "ls"}), call("shell", '{"command": "pwd"}') | {}, why="stop"), ([["tool_use", '{"command": "ls"}{"command": "pwd"}']], "tool_use"))
        for deltas, why, said in (([{"content": "x"}], None, "middle"), ([{"error": {"message": "out of memory"}}], "stop", "out of memory")):
            with self.assertRaises(ModelError) as e:
                self.read(*deltas, why=why)
            self.assertIn(said, str(e.exception))
