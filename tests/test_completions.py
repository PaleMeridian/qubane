"""Services that only have OpenAI's older API, Chat Completions: a stand-in that is as strict as the strictest of them."""

import concurrent.futures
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
                self.json(200, {"data": [{"id": "llama", "context_length": 32000}]}) if self.path.partition("?")[0] == base + "/models" else self.json(404, {})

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
        self.assertIn("This model can't use tools", self.items("error")[-1]["text"])
        self.old.refuse = {"tools": "tool_choice is not supported"}  # this is about something else
        self.say_to("And?")
        self.assertIn("tool_choice", self.items("error")[-1]["text"])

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

    def test_a_service_that_wants_reasoning_with_each_reply(self):
        """As DeepSeek does: a chat that another model answered before must go on there as well."""
        self.say("Hi", [("think", "Hm"), ("tool", "shell", {"command": "ls"})], [("text", "Hello")])
        self.add()
        handler = self.old.server.RequestHandlerClass
        stream = handler.stream

        def strict(h, deltas, why):
            replies = [m for m in self.old.requests[-1]["messages"] if m["role"] == "assistant"] if deltas != [{"content": "A title"}] else []
            if deltas == ["no"] or not all(m.get("reasoning_content") for m in replies):
                said = "It broke" if deltas == ["no"] else "The `reasoning_content` in the thinking mode must be passed back to the API."
                return h.json(400, {"error": {"message": said, "type": "invalid_request_error", "param": None, "code": "invalid_request_error"}})
            stream(h, deltas, why)
        handler.stream = strict
        self.say_to("And you?", [{"content": "never sent"}], [{"reasoning_content": "Mine."}, {"content": "Me too"}])
        self.assertEqual((self.items("error"), self.items("text")[-1]["text"]), ([], "Me too"))
        self.say_to("Again", [{"content": "Yes"}])
        self.assertEqual([m["reasoning_content"] for m in self.old.requests[-1]["messages"] if m["role"] == "assistant"], [" ", " ", "Mine."])
        self.assertEqual(len(self.old.requests), 3)  # it's only refused once
        self.say_to("Once more", ["no"])
        self.say_to("And now?", [{"content": "Fine"}])  # after one that got no reply
        self.assertEqual(self.items("text")[-1]["text"], "Fine")

    def test_removing_it(self):
        """Nothing keeps pointing at it."""
        link = self.add()
        self.say_to("Hi", [{"content": "Hello"}])
        self.settings.save({"model": link.id + ":llama", "agent_models": [link.id + ":llama"], "web_model": link.id + ":llama"})
        self.assertEqual(self.ask("DELETE", "/api/links/" + link.id)[0], 200)
        self.assertEqual((self.settings.agent_models, self.settings.web_model), ([""], ""))
        self.say_to("Hi")
        self.assertIn("was removed. Choose another model", self.items("error")[-1]["text"])

    def test_the_address_of_a_request(self):
        """Many services show that one, and not where their API begins."""
        for base, given in (("/v1", "/v1/chat/completions"), ("/v1", "/v1/responses/"), ("/v1", "/v1/models"), ("/v1beta/openai", "/v1beta/openai/chat/completions"), ("/v1beta/openai", "/v1beta/openai/models")):
            link = self.add(base, given)
            self.assertEqual(link.url, self.old.url + base, given)
        for base in ("/v1", "/openai/v1/"):
            status, said, _ = self.ask("POST", "/api/services", {"kind": "openai", "name": "", "url": self.old.url + "/wrong" + base, "key": ""})
            self.assertEqual((status, said["error"]), (502, "There is no list of models at this address. Is it right?"))

    def test_a_web_page(self):
        self.old = Service()
        self.addCleanup(self.old.close)

        def page(h):
            h.send_response(200)
            h.send_header("content-length", "15")
            h.end_headers()
            h.wfile.write(b"<html>Hi</html>")
        self.old.server.RequestHandlerClass.do_GET = page
        for kind in ("openai", "anthropic"):
            self.assertEqual(self.ask("POST", "/api/services", {"kind": kind, "name": "", "url": self.old.url, "key": ""})[1]["error"], "There is no list of models at this address. Is it right?")

    def test_the_other_kind(self):
        """A service whose models are there, but which isn't asked in the way that was chosen."""
        self.old = Service()
        self.addCleanup(self.old.close)
        works = lambda kind, url: self.ask("POST", "/api/services", {"kind": kind, "name": "", "url": url, "key": ""})
        status, said, _ = works("anthropic", self.old.url)
        self.assertEqual((status, said["error"]), (502, 'This service works like OpenAI. Choose that under "Works like".'))
        self.assertEqual(self.old.requests, [])  # nothing that costs something
        answer = self.old.server.RequestHandlerClass.do_POST

        def like_anthropic(h):
            size = int(h.headers["content-length"])
            if h.path != "/v1/messages":
                h.rfile.read(size)
                return h.json(404, {"detail": "Not Found"})
            self.assertEqual(h.rfile.read(size), b"{}")
            h.json(400, {"type": "error", "error": {"type": "invalid_request_error", "message": "messages: Field required"}})
        self.old.server.RequestHandlerClass.do_POST = like_anthropic
        self.assertIn("works like Anthropic", works("openai", self.old.url)[1]["error"])
        self.assertEqual(works("anthropic", self.old.url + "/v1/messages")[0], 200)
        self.old.server.RequestHandlerClass.do_POST = answer
        self.assertEqual(works("openai", self.old.url)[0], 200)

    def test_it_can_not_tell_whether_it_has_messages(self):
        """Then it's connected: better one that turns out not to work than one that can't be added."""
        for status, body, there in ((500, {}, 200), (401, {}, 200), (404, {"type": "error", "error": {"type": "not_found_error", "message": "model: "}}, 200), (200, {"error": "Unexpected endpoint"}, 502), (404, {}, 502)):
            self.old = Service()
            self.addCleanup(self.old.close)
            self.old.server.RequestHandlerClass.do_POST = lambda h: (h.rfile.read(int(h.headers["content-length"])), h.json(status, body))
            self.assertEqual(self.ask("POST", "/api/services", {"kind": "anthropic", "name": "", "url": self.old.url, "key": ""})[0], there, (status, body))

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

    def ask(self, link, content=None):
        body = {"model": "m", "system": "s", "max_tokens": 1000, "messages": [{"role": "user", "content": content or [{"type": "text", "text": "Hi"}]}], "tools": [], "thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}, "by": "x"}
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

    def test_two_requests_find_out_together_what_it_does_not_take(self):
        """Only one of them learns it. The other one mustn't take it for something else, such as that there is no Responses."""
        PICTURE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": RED}}
        fields = (("include", 400, {"error": {"message": "`include` is not supported", "param": "include"}}), ("prompt_cache_key", 400, {"error": {"message": "`prompt_cache_key` is not supported", "param": "prompt_cache_key"}}),
                  ("summary", 400, {"error": {"message": "reasoning.summary is not supported", "param": "reasoning.summary"}}), ("effort", 400, {"error": {"message": "reasoning.effort is not supported", "param": "reasoning.effort"}}),
                  ("input_image", 404, {"error": {"message": "No endpoints found that support image input", "code": 404}}), ("input_image", 500, {"error": {"message": "image input is not supported - hint: mmproj", "code": 500}}))
        for word, status, error in fields:
            both, paths = threading.Barrier(2), []

            def answer(h, body):
                if not body:
                    return h.json(400, {"error": {"message": "model is required"}})
                paths.append(h.path)
                if '"%s"' % word in json.dumps(body):
                    both.wait(5)  # each is on its way before the other hears anything
                    return h.json(status, error)
                h.says({"type": "response.output_item.added", "output_index": 0, "item": {"type": "message"}}, {"type": "response.output_text.delta", "output_index": 0, "delta": "Hello"},
                       {"type": "response.completed", "response": {}})
            link = self.service(answer)
            link.waits = ()
            if status != 400:  # after these, it's first asked in the other way, as long as no reply came
                link.old, link.sure = False, True
            content = [{"type": "text", "text": "Hi"}] + [PICTURE] * (word == "input_image")
            with concurrent.futures.ThreadPoolExecutor(2) as at_once:
                said = [f.result() for f in [at_once.submit(self.ask, link, content) for _ in range(2)]]
            self.assertEqual((said, paths, link.old), (["Hello"] * 2, ["/responses"] * 4, False), (word, status))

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

    HELLO = ({"type": "response.output_item.done", "output_index": 0, "item": {"type": "message", "content": [{"type": "output_text", "text": "Hello"}]}}, {"type": "response.completed", "response": {}})

    def test_a_first_request_that_is_wrong_in_itself(self):
        """The service has Responses. One refusal, in both ways, doesn't mean that it doesn't."""
        wrong, seen = [True], []

        def answer(h, body):
            seen.append(h.path)
            if wrong[0] or not body:
                return h.json(400, {"error": {"message": "Something else is wrong"}})
            h.says(*self.HELLO) if h.path == "/responses" else h.says()
        link = self.service(answer)
        self.assertIn("Something else", str(self.fails(link)))
        self.assertIn("/chat/completions", seen)
        wrong[0] = False
        self.assertEqual((self.ask(link), link.old, seen[-1]), ("Hello", False, "/responses"))

    def test_reasoning_from_before_it_had_responses(self):
        """After an update, a service can have both. What was kept from Chat Completions isn't an item there."""
        def answer(h, body):
            if not body or not all("type" in i for i in body["input"]):
                return h.json(400, {"error": {"message": "Cannot determine type of 'item'"}})
            h.says(*self.HELLO)
        link = self.service(answer)
        self.assertEqual(self.ask(link), "Hello")
        text = lambda role, *blocks: {"role": role, "content": [*blocks, {"type": "text", "text": "Hi"}]}
        body = {"model": "m", "system": "s", "messages": [text("user"), text("assistant", {"type": "kept", "by": "x", "block": {"reasoning_content": "Hm"}}), text("user")], "output_config": {"effort": "high"}, "by": "x"}
        self.assertEqual("".join(e["delta"].get("text", "") for e in link.stream(body, "s") if e["type"] == "content_block_delta"), "Hello")

    def test_reasoning_that_is_not_encrypted(self):
        """vLLM and llama.cpp show it as it is, and want it back in the same form. One that doesn't take it back is asked without it."""
        item = {"type": "reasoning", "id": "rs_1", "summary": [], "content": [{"type": "reasoning_text", "text": "Hm"}], "encrypted_content": "", "status": "completed"}
        for takes in (True, False):
            sent = []

            def answer(h, body):
                sent.append([i for i in body.get("input", ()) if i["type"] == "reasoning"])
                if not body or sent[-1] and not takes:
                    return h.json(400, {"error": {"message": "Invalid value in input"}})
                h.says({"type": "response.output_item.added", "output_index": 0, "item": dict(item, content=[])}, {"type": "response.reasoning_text.delta", "output_index": 0, "delta": "Hm"},
                       {"type": "response.output_item.done", "output_index": 0, "item": item}, {"type": "response.output_item.done", "output_index": 1, "item": self.HELLO[0]["item"]}, self.HELLO[1])
            link = self.service(answer)
            text = {"type": "text", "text": "Hi"}
            body = {"model": "m", "system": "s", "messages": [{"role": "user", "content": [text]}], "output_config": {"effort": "high"}, "by": "x"}
            kept = [e["kept"] for e in link.stream(body, "s") if e.get("kept")][0]
            body["messages"] += [{"role": "assistant", "content": [{"type": "kept", "by": "x", "block": kept}, text]}, {"role": "user", "content": [text]}]
            self.assertEqual("".join(e["delta"].get("text", "") for e in link.stream(body, "s") if e["type"] == "content_block_delta"), "Hello")
            back = {"type": "reasoning", "summary": [], "content": item["content"]}
            self.assertEqual(sent[2:], [[back]] if takes else [[back], []])  # after the question what it has, and the first request

    def test_reasoning_that_comes_twice(self):
        """Coral and others send the same text as reasoning and as its summary, in pieces that aren't always cut at the same place."""
        said, raw, summed = "The user says the default", "response.reasoning_text.delta", "response.reasoning_summary_text.delta"
        item = {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": said}], "content": [{"type": "reasoning_text", "text": said}]}
        for pieces in ([(raw, "The"), (summed, "The"), (raw, " user says"), (summed, " user says"), (raw, " the default"), (summed, " the default")],
                       [(summed, "The user"), (raw, "The"), (raw, " user says"), (summed, " says the"), (raw, " the default"), (summed, " default")], [(raw, said), (summed, said)]):
            with self.subTest(pieces):
                def answer(h, body):
                    h.says({"type": "response.output_item.added", "output_index": 0, "item": dict(item, summary=[], content=[])}, {"type": "response.reasoning_summary_part.added", "output_index": 0},
                           *({"type": kind, "output_index": 0, "delta": text} for kind, text in pieces),
                           {"type": "response.output_item.done", "output_index": 0, "item": item}, {"type": "response.output_item.done", "output_index": 1, "item": self.HELLO[0]["item"]}, self.HELLO[1])
                body = {"model": "m", "system": "s", "messages": [{"role": "user", "content": [{"type": "text", "text": "Hi"}]}], "output_config": {"effort": "high"}, "by": "x"}
                events = list(self.service(answer).stream(body, "s"))
                self.assertEqual("".join(e["delta"].get("thinking", "") for e in events if e["type"] == "content_block_delta"), said)
                self.assertEqual([e["kept"] for e in events if e.get("kept")], [{"type": "reasoning", "summary": [], "content": item["content"]}])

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

    def test_too_long_in_other_words(self):
        """Each service says it differently. The chat can only be summarized when that's understood. What is about something else stays as it is."""
        long = ("request (9842 tokens) exceeds the available context size (9259 tokens), try increasing it", "Context size has been exceeded.", "This model's maximum context length is 8192 tokens. However, you requested 9000 tokens (8500 in the messages, 500 in the completion).",
                "The decoder prompt (length 40000) is longer than the maximum model length of 32768. Make sure that `max_model_len` is no smaller than the number of text tokens plus multimodal tokens. For image inputs, the number of image tokens depends on the number of images",
                "The engine prompt length 40000 exceeds the max_model_len 32768. Please reduce prompt.", "The input token count (1196265) exceeds the maximum number of tokens allowed (1048576).", "This model's maximum prompt length is 131072 but the request contains 537812 tokens.",
                "Invalid request: Your request exceeded model token limit: 262144 (requested: 291351)", "input length and `max_tokens` exceed context limit: 188240 + 21333 > 200000", "the input length exceeds the context length", "Requested input length 600010 exceeds maximum input length 131071",
                "Range of input length should be [1, 129024]", "Prompt exceeds max length", "Input validation error: `inputs` tokens + `max_new_tokens` must be <= 131073. Given: 600035 `inputs` tokens and 16 `max_new_tokens`")
        other = ("max_tokens: 64000 > 32000, which is the maximum allowed number of output tokens for claude-x", "max_tokens is too large: 64000. This model supports at most 16384 completion tokens", "`max_tokens` must be less than or equal to `8192`, the maximum value for `max_tokens` is less than the `context_window` for this model",
                 "'max_tokens' or 'max_completion_tokens' is too large: 64000. This model's maximum context length is 32768 tokens and your request has 100 input tokens", "Rate limit reached for m on tokens per min (TPM): Limit 30000, Used 22999, Requested 12528.", "Too many tokens per minute", "Too many tokens, please wait before trying again.",
                 "Too many requests", "messages.0.content.1.image.source.base64.data: At least one of the image dimensions exceed max allowed size: 8000 pixels", "image exceeds 10 MB maximum: 12000000 bytes > 10485760 bytes", "The number of image tokens (9000) exceeds the maximum allowed", "Request exceeds the maximum size")
        said, status = [""], [400]
        for kind in (OpenAI, Anthropic):
            link = self.service(lambda h, body: h.json(status[0] if body else 400, {"error": said[0]}), kind, old=False)
            for texts, is_long in ((long, True), (other, False)):
                for text in texts:
                    for status[0] in (400,) if is_long else (400, 429):
                        said[0] = {"message": text, "type": "invalid_request_error" if status[0] == 400 else "rate_limit_error"}
                        with self.subTest(text, kind=kind.kind, status=status[0]):
                            self.assertEqual("prompt is too long" in str(self.fails(link)), is_long)
            status[0], said[0] = 400, {"code": 400, "type": "exceed_context_size_error", "message": "too much"}
            self.assertIn("prompt is too long", str(self.fails(link)))
        event = {"type": "error", "error": {"type": "api_error", "code": 500, "message": "Context size has been exceeded."}}  # in a stream
        for kind in (OpenAI, Anthropic):
            self.assertIn("prompt is too long", str(self.fails(self.service(lambda h, body: h.says(event), kind, old=False))))

    def test_how_much_llama_cpp_holds(self):
        self.assertEqual([llm.window(m) for m in ({"id": "a", "meta": {"n_ctx": 32768, "n_ctx_train": 262144}}, {"id": "a", "meta": None}, {"id": "a", "context_length": 9000, "meta": {"n_ctx": 0}})], [32768, None, 9000])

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
