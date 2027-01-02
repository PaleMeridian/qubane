"""Qubane's own clients against the stand-ins for Claude and Antigravity, in all that those can do: tests/fake_claude.py as strict as the
real API, and the programs in their containers with tests/fake_docker.py in the place of Docker. Nothing here needs Docker or the internet.

What Qubane gets wrong stands here as an expected failure. When it's repaired, the test says so."""

import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

from qubane import antigravity, claude_code, llm, program
from qubane.engine import Engine
from qubane.links import Links
from qubane.llm import Anthropic, ModelError
from qubane.settings import Settings
from tests import fake_agy, fake_claude_code
from tests.fake_agy import FakeAgy
from tests.fake_claude import KEY, FakeClaude
from tests.fake_claude_code import FakeClaudeCode
from tests.fake_docker import FakeDocker
from tests.test_chat import PIXEL, NoContainer

HERE = os.path.dirname(os.path.abspath(__file__))
SHORT = (0.01,) * 4  # seconds between tries
TOOL = {"name": "shell", "description": "Runs a command", "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}


def user(*blocks):
    return {"role": "user", "content": [{"type": "text", "text": b} if isinstance(b, str) else b for b in blocks]}


class Told:
    """What came of one reply."""

    def __init__(self, events, by="me"):
        self.events, self.blocks, self.stop, self.usage = [], {}, None, {}
        for e in events:
            self.events.append(e)
            n = e.get("index")
            if e["type"] == "content_block_start":
                self.blocks[n] = dict(e["content_block"], json="")
            elif e["type"] == "content_block_delta":
                for field, where in (("text", "text"), ("thinking", "thinking"), ("partial_json", "json")):
                    if field in e["delta"]:
                        self.blocks[n][where] = self.blocks[n].get(where, "") + e["delta"][field]
            elif e["type"] == "content_block_stop":
                self.blocks[n]["kept"] = e.get("kept")
            elif e["type"] == "message_delta":
                self.stop, self.usage = e["delta"]["stop_reason"], e["usage"]
        self.content = []  # as the engine puts it into the conversation
        for b in self.blocks.values():
            if b.get("kept"):
                self.content.append({"type": "kept", "by": by, "block": b["kept"]})
            if b["type"] == "text":
                self.content.append({"type": "text", "text": b["text"]})
            elif b["type"] == "tool_use":
                self.content.append({"type": "tool_use", "id": b["id"], "name": b["name"], "input": json.loads(b["json"] or "{}")})

    def said(self, kind="text"):
        return [b["thinking" if kind == "thinking" else "text"] for b in self.blocks.values() if b["type"] == kind]

    def calls(self):
        return [b for b in self.content if b["type"] == "tool_use"]


class Api(unittest.TestCase):
    """The API itself: llm.Anthropic."""

    def setUp(self):
        self.api = FakeClaude(strict=True)
        self.addCleanup(self.api.close)
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        self.settings = Settings(folder, anthropic_url=self.api.url, anthropic_key=KEY)
        for thing, name, value in ((Anthropic, "home", self.api.url), (Anthropic, "waits", SHORT)):
            patch = mock.patch.object(thing, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.link = Anthropic(self.settings)
        self.list = {m["id"]: m for m in self.link.models()}
        self.link.limits = lambda model: self.list.get(model, {})
        self.told = []

    def body(self, *messages, model="claude-opus-5-6", effort="high", tools=(TOOL,), system="You are here to help. " * 200):
        return {"model": model, "max_tokens": 64000, "system": system, "messages": list(messages), "tools": list(tools), "thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": effort}, "by": "me"}

    def ask(self, *messages, **options):
        return Told(self.link.stream(self.body(*messages, **options), "chat"))

    def fails(self, *messages, **options):
        with self.assertRaises(ModelError) as e:
            self.ask(*messages, **options)
        return e.exception

    def go_on(self, *said, **options):
        """A whole conversation: every message gets its answer, and calls get results until there are no more."""
        messages, all_told = [], []
        for text in said:
            messages.append(user(text))
            while True:
                told = self.ask(*messages, **options)
                all_told.append(told)
                messages.append({"role": "assistant", "content": told.content})
                if not told.calls():
                    break
                messages.append(user(*({"type": "tool_result", "tool_use_id": c["id"], "content": "out of " + c["input"].get("command", "")} for c in told.calls())))
        self.messages = messages
        return all_told

    def test_the_list_of_models(self):
        opus = self.list["claude-opus-5-6"]
        self.assertEqual((opus["name"], opus["context"], opus["out"], opus["efforts"], opus["adaptive"]), ("Claude Opus 5.6", 1000000, 128000, list(llm.EFFORTS), True))
        self.assertEqual({k: self.list["claude-haiku-4-5-20251001"].get(k) for k in ("efforts", "adaptive", "thinks")}, {"efforts": None, "adaptive": False, "thinks": True})

    def test_plain_answers(self):
        one, two = self.go_on("Hello", "!sample\n!long 300")
        self.assertEqual((one.said(), one.stop), (["You said: Hello"], "end_turn"))
        self.assertEqual(len("".join(two.said()).split()), 300 + len(fake_claude_words()))
        self.assertEqual(self.api.refused, [])

    def test_what_is_cached(self):
        """The second request reads what the first one wrote, and pays only for what is new."""
        one, two = self.go_on("Hello", "And now?")
        self.assertGreater(one.usage["cache_creation"]["ephemeral_1h_input_tokens"], 1000)
        self.assertEqual(two.usage["cache_read_input_tokens"], one.usage["cache_creation_input_tokens"])
        self.assertLess(two.usage["cache_creation_input_tokens"] + two.usage["input_tokens"], 60)

    def test_reasoning_and_tools(self):
        """Signed reasoning goes back as it came, also what only the service can read, for calls one after another and at once."""
        told = self.go_on('!think Let me see.\n!text I look.\n!tool shell {"command": "ls"}\n!next\n!redacted\n!tool shell {"command": "a"}\n!tool shell {"command": "b"}\n!next\n!think Both.\n!text Two.', "!think Again.\n!text Yes.")
        self.assertEqual([len(t.calls()) for t in told], [1, 2, 0, 0])
        self.assertEqual((told[0].said("thinking"), told[0].stop, told[2].said()), (["Let me see."], "tool_use", ["Two."]))
        self.assertEqual(self.api.refused, [])
        sent = self.api.requests[-1]["body"]["messages"]
        self.assertEqual([b["type"] for b in sent[3]["content"]], ["redacted_thinking", "tool_use", "tool_use"])
        self.assertEqual([b["content"] for b in sent[4]["content"]], ["out of a", "out of b"])

    def test_an_older_model(self):
        """It wants a number of tokens to think with, and knows no effort."""
        told = self.go_on('!think Hm.\n!tool shell {"command": "ls"}\n!next\n!text Done it.', model="claude-haiku-4-5-20251001")
        self.assertEqual((told[-1].said(), self.api.refused), (["Done it."], []))
        self.assertEqual(self.api.requests[-1]["body"]["thinking"], {"type": "enabled", "budget_tokens": 20000})

    def test_pictures(self):
        picture = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PIXEL}}
        self.assertEqual(self.ask(user("Look", picture)).stop, "end_turn")
        wrong = {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": PIXEL}}
        self.assertIn("appears to be a image/png", str(self.fails(user("Look", wrong))))

    def test_a_picture_that_a_tool_gave(self):
        picture = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PIXEL}}
        first = self.ask(user('!tool shell {"command": "ls"}'))
        call = first.calls()[0]["id"]
        self.ask(user('!tool shell {"command": "ls"}'), {"role": "assistant", "content": first.content}, user({"type": "tool_result", "tool_use_id": call, "content": [{"type": "text", "text": "it"}, picture]}, "Well?"))
        self.assertEqual(self.api.refused, [])

    def test_errors(self):
        for text, kind, said in (("!error 529 overloaded_error Overloaded", "overloaded_error", "The Claude service is overloaded"), ("!error 403 permission_error No.", "permission_error", "No."),
                                 ("!error 413 request_too_large Request exceeds the maximum size", "invalid_request_error", "maximum size"), ("!text Half\n!break Overloaded", "overloaded_error", "Overloaded"),
                                 ("!text Half\n!cut", "connection", "")):
            with self.subTest(text):
                e = self.fails(user(text))
                self.assertEqual(e.kind, kind)
        self.assertEqual(self.fails(user("!error 429 rate_limit_error Slow down after=70")).after, 70)

    def test_it_tries_again(self):
        self.assertEqual(self.ask(user("!error 529 overloaded_error Overloaded times=2\n!text Now.")).said(), ["Now."])
        self.assertEqual(len(self.api.requests), 3)
        self.assertEqual(self.ask(user("!error 429 rate_limit_error Slow times=1\n!text There.")).said(), ["There."])

    def test_it_ends_early(self):
        self.assertEqual(self.ask(user("!text A long story\n!limit")).stop, "max_tokens")
        told = self.ask(user("!text I\n!refuse cyber"))
        self.assertEqual((told.stop, told.events[-2]["delta"]["stop_details"]["category"]), ("refusal", "cyber"))

    def test_only_a_wait(self):
        """Signs of life while nothing happens aren't taken for anything else."""
        with mock.patch("tests.fake_claude.min", lambda a, b: 0.05, create=True):
            self.assertEqual(self.ask(user("!wait 0.3\n!text Late")).said(), ["Late"])

    def test_the_service_has_trouble(self):
        for name, kind in (("overloaded", "overloaded_error"), ("too many requests", "rate_limit_error"), ("spending limit reached", "rate_limit_error"), ("no credit", "invalid_request_error"),
                           ("key revoked", "authentication_error"), ("broken", "api_error"), ("gateway page", "api_error"), ("service down", "connection")):
            with self.subTest(name), mock.patch.object(threading.Event, "wait", lambda *a: False):
                on, off = self.api.switches[name]
                on()
                try:
                    e = self.fails(user("Hello"))
                finally:
                    off()
                self.assertEqual(e.kind, kind)
                self.assertNotIn("<", self.link.explain(e))
        self.assertEqual(self.ask(user("Hello")).stop, "end_turn")

    def test_a_spending_limit_isnt_tried_again(self):
        self.api.switches["spending limit reached"][0]()
        e = self.fails(user("Hello"))
        self.assertEqual(len(self.api.requests), 1)
        self.assertRegex(self.link.explain(e), "^You have reached your API usage limits.*regain access")

    def test_a_wrong_key(self):
        self.settings.anthropic_key = "sk-ant-other"
        e = self.fails(user("Hello"))
        self.assertIn("didn't accept the key", self.link.explain(e))
        self.assertEqual(len(self.api.requests), 1)  # asking again wouldn't help
        with self.assertRaises(ModelError):
            self.link.models()

    def test_one_question(self):
        """For a title. A model that always thinks refuses to go without, and is asked in another way."""
        for model in self.list:
            with self.subTest(model):
                self.assertEqual(self.link.ask(model, "Give this chat a title.", "Hello")[0], "A fitting title")

    def test_another_beginning(self):
        """Reasoning only counts behind what was in front of it. When you switch off a tool, or a picture is left out, the service refuses
        it, and then it goes on without."""
        self.go_on("!think One.\n!text 1", "!think Two.\n!text 2")
        told = self.ask(*self.messages, user("!text 3"), tools=())
        self.assertEqual(told.said(), ["3"])
        self.assertIn("bound to a different conversation", self.api.refused[0])
        before = len(self.api.refused)
        # and what it thinks from here on counts again
        self.messages += [user("!text 3"), {"role": "assistant", "content": told.content}]
        for n in range(4, 6):
            told = self.ask(*self.messages, user("!think More.\n!text %d" % n), tools=())
            self.messages += [user("!think More.\n!text %d" % n), {"role": "assistant", "content": told.content}]
        self.assertEqual((told.said(), len(self.api.refused)), (["5"], before))

    def test_what_the_stand_in_refuses(self):
        """That it's as strict as it says: requests that Qubane never makes."""
        good = {"model": "claude-opus-5-6", "max_tokens": 100, "messages": [user("Hi")]}
        call = lambda *results: [user("Hi"), {"role": "assistant", "content": [{"type": "tool_use", "id": "a", "name": "shell", "input": {}}]}, *results]
        mark = {"cache_control": {"type": "ephemeral"}}
        for words, change in ((r"`tool_use` ids were found without `tool_result` blocks immediately after: a", {"messages": call(user("Well?"))}),
                              ("immediately after: a", {"messages": call(user("first", {"type": "tool_result", "tool_use_id": "a", "content": "x"}))}),
                              ("unexpected `tool_use_id`", {"messages": [user({"type": "tool_result", "tool_use_id": "b", "content": "x"})]}),
                              ("must be non-empty", {"messages": [user("")]}), ("non-whitespace", {"messages": [user(" \n")]}), ("nonsense: Extra inputs", {"nonsense": 1}),
                              ("text.phase: Extra inputs", {"messages": [user({"type": "text", "text": "x", "phase": "y"})]}), ("maximum of 4 blocks", {"messages": [user(*[dict(type="text", text="x", **mark)] * 5)]}),
                              ("must not come after", {"system": [dict(type="text", text="x", **mark)], "messages": [user({"type": "text", "text": "x", "cache_control": {"type": "ephemeral", "ttl": "1h"}})]}),
                              ("maximum allowed number", {"max_tokens": 200000}), ("enabled\" is not supported", {"thinking": {"type": "enabled", "budget_tokens": 1024}}),
                              ("greater than or equal to 1024", {"model": "claude-haiku-4-5-20251001", "thinking": {"type": "enabled", "budget_tokens": 10}}),
                              ("must be greater than `thinking.budget_tokens`", {"model": "claude-haiku-4-5-20251001", "thinking": {"type": "enabled", "budget_tokens": 1024}}),
                              ("Invalid `signature`", {"messages": [user("Hi"), {"role": "assistant", "content": [{"type": "thinking", "thinking": "x", "signature": "y"}, {"type": "text", "text": "z"}]}, user("So?")]}),
                              ("prefill", {"messages": [user("Hi"), {"role": "assistant", "content": "I"}]}), ("at least one message", {"messages": []}), ("prompt is too long", {"messages": [user("x" * 4100000)]}),
                              ("model: gpt", {"model": "gpt"})):
            with self.subTest(words):
                raw = json.dumps(dict(good, **change)).encode()
                request = urllib.request.Request(self.api.url + "/v1/messages", raw, {"x-api-key": KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"})
                with self.assertRaises(urllib.error.HTTPError) as e:
                    urllib.request.urlopen(request)
                error = json.loads(e.exception.read())
                self.assertRegex(error["error"]["message"], words)
                self.assertEqual((error["request_id"], error["type"]), (e.exception.headers["request-id"], "error"))


class Chats(unittest.TestCase):
    """The whole engine with the API at its strictest: nothing that a chat goes through may lead to a request that it refuses."""

    def setUp(self):
        self.api = FakeClaude(strict=True)
        self.addCleanup(self.api.close)
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        for thing, name, value in ((Anthropic, "home", self.api.url), (Anthropic, "waits", SHORT)):
            patch = mock.patch.object(thing, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        settings = Settings(folder, anthropic_url=self.api.url, anthropic_key=KEY, model="anthropic:claude-opus-5-6")
        self.box = NoContainer(settings)
        links = Links(settings, self.box)
        links.look("anthropic")
        self.engine = Engine(self.box, links)
        self.cid = self.engine.create()
        self.run_ = self.engine.run(self.cid)

    def until(self, what, seconds=15):
        end = time.time() + seconds
        while not what():
            self.assertLess(time.time(), end, [(i["kind"], i["data"].get("text")) for i in self.box.store.items(self.cid)])
            time.sleep(0.01)

    def say(self, text, **options):
        self.run_.send(text, **options)
        self.until(lambda: self.run_.state == "idle")
        item = self.box.store.items(self.cid)[-1]
        return item["kind"], item["data"].get("text", "")

    def refused(self):
        """What it refused. That reasoning no longer counts because something before it changed is Qubane's way to find that out."""
        return [r for r in self.api.refused if "bound to a different conversation" not in r and "thinking.type.disabled" not in r]

    def test_a_message_between_two_steps(self):
        """It comes as a thinking block. The same model gets that back, and another one gets its text."""
        self.assertEqual(self.say('!think Hm.\n!update Found it.\n!tool shell {"command": "ls"}\n!next\n!text Good.'), ("text", "Good."))
        self.assertEqual([(i["kind"], i["data"].get("text")) for i in self.box.store.items(self.cid)][1:3], [("reasoning", "Hm."), ("text", "Found it.")])
        self.say("And?")
        self.assertEqual([b["type"] for b in self.api.requests[-1]["body"]["messages"][1]["content"]], ["thinking", "thinking", "tool_use"])
        self.engine.edit(self.cid, model="anthropic:claude-sonnet-5-6")
        self.say("And?")
        self.assertEqual([b.get("text", b["type"]) for b in self.api.requests[-1]["body"]["messages"][1]["content"]], ["Found it.", "tool_use"])
        self.assertEqual(self.refused(), [])

    def test_what_was_blocked_is_not_sent_again(self):
        sent = lambda: json.dumps(self.api.requests[-1]["body"]["messages"])
        self.say("My dog is Rex.")
        self.say("My name is Ann.\n!text Half of it\n!refuse cyber")
        notice, user = self.box.store.items(self.cid)[-1], self.box.store.items(self.cid)[-3]
        self.assertEqual(notice["data"], {"text": "Anthropic API blocked this message (cyber). This request was declined because it could enable harm. The model won't see it again.", "edit": user["id"]})
        self.assertEqual(self.say("And now?"), ("text", "You said: And now?"))
        self.assertEqual([w in sent() for w in ("Rex", "Ann", "Half", "And now?")], [True, False, False, True])
        self.assertIsNone(next(i for i in self.box.store.items(self.cid) if i["id"] == notice["id"])["data"]["edit"])
        self.run_.summarize()
        self.until(lambda: self.run_.state == "idle" and self.box.store.items(self.cid)[-1]["kind"] == "summary")
        self.assertNotIn("Ann", sent())
        self.assertEqual(self.run_.rewind(user["id"])["text"].split("\n")[0], "My name is Ann.")
        self.assertEqual(self.refused(), [])

    def test_a_result_that_was_blocked(self):
        """What was done before it stays, and so does the message."""
        self.say('My name is Ann.\n!tool shell {"command": "ls"}\n!next\n!refuse')
        notice = self.box.store.items(self.cid)[-1]["data"]
        self.assertEqual(notice, {"text": "Anthropic API blocked what the model had just read. The model won't see it again."})
        self.say("Go on")
        rows = self.api.requests[-1]["body"]["messages"]
        self.assertIn("Ann", json.dumps(rows[0]))
        self.assertEqual((rows[1]["content"][-1]["type"], rows[2]["content"][0]["content"]), ("tool_use", llm.LEFT_OUT))
        self.assertEqual(self.refused(), [])

    def test_a_long_day(self):
        tools = '!think Hm.\n!tool shell {"command": "ls"}\n!tool shell {"command": "pwd"}\n!next\n!redacted\n!text Good.'
        self.assertEqual(self.say(tools), ("text", "Good."))
        self.assertEqual(self.say(tools), ("text", "Good."))
        self.assertEqual(self.api.refused, [r for r in self.api.refused if "disabled" in r])  # and nothing has changed on the way
        self.engine.edit(self.cid, tools_off=["websearch"])
        self.assertEqual(self.say(tools), ("text", "Good."))
        for model in ("claude-haiku-4-5-20251001", "claude-sonnet-5-6", "claude-haiku-5-5", "claude-opus-5-6"):
            self.engine.edit(self.cid, model="anthropic:" + model)
            self.assertEqual(self.say(tools), ("text", "Good."))
        self.assertEqual(self.say("!text Half\n!refuse cyber")[0], "notice")
        self.assertEqual(self.say("!think Only\n!limit\n!next\n!text The rest"), ("text", "The rest"))
        self.assertEqual(self.say("!redacted\n!text Half\n!break Overloaded")[0], "error")
        self.assertEqual(self.say("!redacted\n!text Half\n!cut")[0], "error")
        self.assertEqual(self.say("Go on", images=[{"type": "image/png", "data": PIXEL}] * 10), ("text", "You said: Go on"))
        self.assertEqual(self.say(tools, images=[{"type": "image/png", "data": PIXEL}] * 15), ("text", "Good."))
        self.run_.send('!think Long\n!tool shell {"command": "long"}\n!tool shell {"command": "never"}')
        self.until(lambda: "long" in self.box.did)
        self.run_.stop()
        self.until(lambda: self.run_.state == "idle")
        self.assertEqual(self.say("!think Well.\n!text On"), ("text", "On"))
        self.run_.summarize()
        self.until(lambda: self.run_.state == "idle" and self.box.store.items(self.cid)[-1]["kind"] == "summary")
        self.assertEqual(self.say(tools), ("text", "Good."))
        self.assertEqual(self.refused(), [])


def fake_claude_words():
    from tests.directions import SAMPLE
    return SAMPLE.split()


class Programs(unittest.TestCase):
    """Claude Code and Antigravity as you connect them on the page, without Docker."""

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        self.claude, self.agy = FakeClaudeCode(), FakeAgy()
        self.docker = FakeDocker(tempfile.mkdtemp(dir=self.data), {"qubane-claude": self.claude, "qubane-antigravity": self.agy})
        for thing in (self.docker, self.claude, self.agy):
            self.addCleanup(thing.close)
        for patch in (mock.patch.dict(os.environ, PATH=self.docker.bin + ":" + os.environ["PATH"]), mock.patch.object(claude_code.ClaudeCode, "opens", fake_claude_code.OPENS),
                      mock.patch.object(antigravity.Antigravity, "opens", fake_agy.OPENS), mock.patch.object(NoContainer, "_network_up", lambda self: None)):
            patch.start()
            self.addCleanup(patch.stop)
        self.settings = Settings(self.data)
        self.box = NoContainer(self.settings)
        self.links = Links(self.settings, self.box)
        self.addCleanup(self.links.close)
        self.engine = Engine(self.box, self.links)
        self.cid = self.engine.create()

    def until(self, what, seconds=15):
        end = time.time() + seconds
        while not what():
            self.assertLess(time.time(), end, "it didn't happen: %s" % [(i["kind"], i["data"].get("text")) for i in self.box.store.items(self.cid)])
            time.sleep(0.01)

    def begin(self, link):
        """The address of the page. The first time it only comes later, because the program has to be downloaded."""
        url = link.sign_in()
        self.until(lambda: url or (link.shown() or {}).get("url") or (link.shown() or {}).get("problem"))
        return url or link.shown()["url"]

    def press(self, url, answer):
        """What the browser does with a button on the sign-in page."""
        return urllib.request.urlopen(url + "&answer=" + answer, timeout=10).read().decode()

    def connect(self, name):
        link = self.links.all[name]
        self.links.lists.pop(name, None)
        url = self.begin(link)
        self.assertIn("Allow this program", urllib.request.urlopen(url).read().decode())
        self.assertIn("You're signed in", self.press(url, "allow"))
        self.until(lambda: link.connected() and not link.shown() and name in self.links.lists)
        return link

    def say(self, text, model=None):
        if model:
            self.engine.edit(self.cid, model=model)
        run = self.engine.run(self.cid)
        run.send(text)
        self.until(lambda: run.state == "idle")
        return self.last()

    def last(self):
        item = self.box.store.items(self.cid)[-1]
        return item["kind"], item["data"].get("text", "")

    def kinds(self):
        return [i["kind"] for i in self.box.store.items(self.cid)]

    # -- Claude Code

    def test_claude_code_from_start_to_end(self):
        link = self.links.all["claude"]
        self.assertFalse(link.connected())
        self.connect("claude")
        self.assertEqual((link.account(), link.shown()), ("me@example.com, Max", None))
        self.assertEqual([m["id"] for m in self.links.models()], ["claude:claude-" + m for m in ("opus-5-6", "fable-5-2", "sonnet-5-6", "haiku-5-5", "opus-5-5", "sonnet-5-5")])
        self.until(lambda: self.settings.model == "claude:claude-opus-5-6")  # the one that Claude Code itself starts with
        self.assertEqual(self.say("Hello", "claude:claude-opus-5-6"), ("text", "You said: Hello"))
        self.assertEqual(self.say('!think Hm.\n!tool shell {"command": "ls"}\n!tool shell {"command": "pwd"}\n!next\n!text Both.'), ("text", "Both."))
        self.assertEqual((self.box.did, self.kinds()[-5:]), (["ls", "pwd"], ["user", "reasoning", "tool", "tool", "text"]))
        self.assertEqual(self.links.usage()[0]["windows"]["five_hour"]["utilization"], 0.12)
        self.assertTrue(link.sign_out())
        self.assertFalse(link.connected() or os.path.exists(link.folder + "/claude/.credentials.json"))
        self.assertIn("isn't connected", self.say("Hello?")[1])

    def test_a_deleted_chat_is_deleted_there_too(self):
        folder = self.links.all["claude"].folder
        os.makedirs(folder + "/work", exist_ok=True)
        os.makedirs(folder + "/claude/projects/-data-work")
        files = {name: "%s/claude/projects/-data-work/%s.jsonl" % (folder, name) for name in ("stays", "goes", "nobodys")}
        for path in files.values():
            open(path, "w").close()
        with open(folder + "/work/sessions.json", "w") as f:
            json.dump({"qubane-%s-0123456789ab" % self.cid: {"cc_session": "stays"}, "qubane-gone-0123456789ab": {"cc_session": "goes"}}, f)
        self.engine.delete(self.engine.create())
        self.until(lambda: not os.path.exists(files["goes"]) and not os.path.exists(files["nobodys"]))
        with open(folder + "/work/sessions.json") as f:
            self.assertEqual(([v["cc_session"] for v in json.load(f).values()], os.path.exists(files["stays"])), (["stays"], True))
        self.connect("claude")
        self.say("Hello", "claude:claude-opus-5-6")
        with self.assertNoLogs("qubane"):  # and while it runs, by asking it
            self.links.tidy(lambda session: True)
        self.assertFalse(os.path.exists(files["stays"]))

    def test_a_deleted_chat_is_deleted_at_antigravity_too(self):
        link = self.connect("antigravity")
        said = lambda: "".join(open(p).read() for p in glob.glob(link.folder + "/.gemini/antigravity-cli/conversations/*"))
        self.say("My name is Ann.", "antigravity:gemini-4-neon")
        self.say("!text Half\n!refuse")
        self.say("Hello")
        first, self.cid = self.cid, self.engine.create()
        self.say("My name is Bob.", "antigravity:gemini-4-neon")
        self.assertIn("Ann", said())
        self.engine.delete(first)
        self.until(lambda: "Ann" not in said())
        self.assertIn("Bob", said())
        self.assertNotIn("Ann", open(link.file).read())
        self.assertEqual(self.say("Hello"), ("text", "You said: Hello"))
        self.assertNotIn("My name", json.dumps(self.agy.requests[-1]["body"]["prompt"]))  # it goes on in the same conversation

    def test_claude_code_sign_ins_that_dont_work(self):
        link = self.links.all["claude"]
        self.press(self.begin(link), "deny")
        self.until(lambda: link.shown().get("problem"))
        self.assertRegex(link.shown()["problem"], "^Claude Code didn't sign you in: .*access_denied")
        self.begin(link)
        link.code("wrong#code")
        self.until(lambda: link.shown().get("problem"))
        self.begin(link)
        link.cancel()
        self.assertIsNone(link.shown())
        self.until(lambda: not any(n.endswith("-sign-in") for n in self.docker.containers))
        self.assertFalse(link.connected())

    def test_claude_code_with_a_code(self):
        """For a browser on another PC: the page shows a code, and you type it in."""
        link = self.links.all["claude"]
        link.code(re.search("<code>(.+?)</code>", self.press(self.begin(link), "code"))[1])
        self.until(lambda: "claude" in self.links.lists)
        self.assertEqual(link.account(), "me@example.com, Max")

    def test_the_plan_is_used_up(self):
        self.connect("claude")
        self.claude.switches["plan used up"][0]()
        kind, text = self.say("Hello", "claude:claude-opus-5-6")
        self.assertEqual(kind, "error")
        self.assertIn("You've reached a usage limit. You've hit your limit", text)
        self.assertEqual(self.links.usage()[0]["windows"]["five_hour"]["utilization"], 1.0)
        self.claude.switches["plan used up"][1]()
        self.assertEqual(self.say("Hello again"), ("text", "You said: Hello again"))

    def test_claude_code_was_signed_out(self):
        self.connect("claude")
        for name in ("sign-in expired", "signed out by Claude"):
            self.claude.switches[name][0]()
            self.assertEqual(self.say("Hello", "claude:claude-opus-5-6"), ("error", "Claude Code's sign-in is over. Sign in again in Settings, under Connections."))
        self.connect("claude")
        self.assertEqual(self.say("Hello again"), ("text", "You said: Hello again"))

    def test_signing_out_during_a_reply(self):
        for name, called, model in (("claude", "Claude Code", "claude:claude-opus-5-6"), ("antigravity", "Antigravity", "antigravity:gemini-4-neon")):
            with self.subTest(name):
                self.connect(name)
                self.engine.edit(self.cid, model=model)
                run = self.engine.run(self.cid)
                run.send("!text Half\n!wait 20")
                self.until(lambda: self.last() == ("text", "Half"))
                self.links.all[name].sign_out()
                self.until(lambda: run.state == "idle")
                self.assertEqual(self.last(), ("error", "You signed out of %s, so this ended. Connect it again in Settings, or choose another model." % called))

    def test_a_chat_in_persistent_mode_waits_for_the_sign_in(self):
        self.connect("claude")
        self.engine.edit(self.cid, model="claude:claude-opus-5-6", persistent=True)
        run = self.engine.run(self.cid)
        for name in ("sign-in expired", "signed out by Claude"):
            self.claude.switches[name][0]()
            run.send("!text On it goes.\n!tool finish {}\n!next\n!tool finish {\"reason\": \"done\"}\n!next\n!text All of it.")
            self.until(lambda: run.state == "idle")  # it says so and ends, whatever words Claude Code has for it
            self.assertEqual(self.last(), ("error", "Claude Code's sign-in is over. Sign in again in Settings, under Connections. The model goes on by itself after that."))
            self.connect("claude")
            self.until(lambda: self.kinds()[-1] != "error" and run.state == "idle")
            self.assertEqual(self.last(), ("text", "All of it."))
        self.claude.switches["signed out by Claude"][0]()
        run.send("And now?")
        self.until(lambda: run.state == "idle")
        self.engine.edit(self.cid, persistent=False)
        self.connect("claude")
        self.assertEqual((run.state, self.kinds()[-1]), ("idle", "error"))

    def test_stop_while_a_program_is_started(self):
        """It works at once, and the start goes on for the others. All wait for the same one, also the titles."""
        for name, model in (("claude", "claude:claude-opus-5-6"), ("antigravity", "antigravity:gemini-4-neon")):
            with self.subTest(name):
                link = self.connect(name)
                link.stop()
                free, starts, real = threading.Event(), [], link._start
                self.addCleanup(free.set)
                with mock.patch.object(link, "_start", lambda: (starts.append(1), free.wait(20), real())):
                    self.cid = first = self.engine.create()
                    second = self.engine.create()
                    for cid in (first, second):
                        self.engine.edit(cid, model=model)
                        self.engine.run(cid).send("Hello")
                    self.until(lambda: starts and self.engine.run(first).close)
                    self.engine.run(first).stop()
                    self.until(lambda: self.engine.run(first).state == "idle", 3)
                    self.assertEqual((self.engine.run(second).state, self.kinds()), ("thinking", ["user"]))
                    free.set()
                    self.cid = second
                    self.until(lambda: self.engine.run(second).state == "idle")
                    self.assertEqual((self.last(), len(starts)), (("text", "You said: Hello"), 1))
                self.cid = first
                self.assertEqual(self.say("Next"), ("text", "You said: Next"))

    def test_a_title_doesnt_hold_up_a_start_that_fails(self):
        link = self.connect("claude")
        link.stop()
        both, starts = threading.Event(), []

        def fails():
            starts.append(1)
            both.wait(5)
            raise ModelError("connection", "Its container doesn't start.")
        with mock.patch.object(link, "_start", fails), mock.patch.object(self.links, "ask", side_effect=lambda *a, real=self.links.ask, **k: (threading.Timer(0.2, both.set).start(), real(*a, **k))[1]):
            self.assertEqual(self.say("Hello", "claude:claude-opus-5-6")[0], "error")
        self.assertEqual(len(starts), 1)

    def test_claude_code_doesnt_start(self):
        self.connect("claude")
        self.claude.switches["program can't start"][0]()
        quick = types.SimpleNamespace(time=lambda: time.time() * 40, sleep=lambda s: time.sleep(0.05))  # it waits for 40 seconds
        with mock.patch.object(program, "time", quick):
            kind, text = self.say("Hello", "claude:claude-opus-5-6")
        self.assertEqual(kind, "error")
        self.assertRegex(text, r"(?s)^Claude Code doesn't answer. Its container doesn't start: .*ImportError")
        self.claude.switches["program can't start"][1]()
        self.assertEqual(self.say("Hello again"), ("text", "You said: Hello again"))

    def test_what_claude_code_tells_in_a_reply(self):
        self.connect("claude")
        for text, kind, said in (("!text Half\n!break Overloaded", "error", "overloaded"), ("!error 400 invalid_request_error No such thing", "error", "No such thing"), ("!text Half\n!cut", "error", "")):
            with self.subTest(text), mock.patch("qubane.engine.PAUSES", (0,), create=True):
                got = self.say(text, "claude:claude-opus-5-6")
                self.assertEqual(got[0], kind)
                self.assertIn(said, got[1])

    # -- Antigravity

    def test_antigravity_from_start_to_end(self):
        link = self.links.all["antigravity"]
        self.connect("antigravity")
        self.assertEqual(link.account(), "me@example.com")
        models = {m["id"]: m for m in self.links.models()}
        self.assertEqual(models["antigravity:gemini-4-neon"]["efforts"], ["low", "medium", "high", "xhigh"])
        self.assertEqual(self.say("Hello", "antigravity:gemini-4-neon"), ("text", "You said: Hello"))
        self.assertEqual(self.say('!think Hm.\n!text I look.\n!tool shell {"command": "ls"}\n!tool shell {"command": "pwd"}\n!next\n!text Both.'), ("text", "Both."))
        self.assertEqual((self.box.did, self.kinds()[-6:]), (["ls", "pwd"], ["user", "reasoning", "text", "tool", "tool", "text"]))
        self.engine.edit(self.cid, model="antigravity:gemini-4-carbon", effort="max")
        self.say("And you?")
        self.assertEqual([self.agy.requests[-1]["body"][k] for k in ("model", "effort")], ["gemini-4-carbon", "high"])
        self.assertAlmostEqual(self.links.usage()[0]["windows"]["Gemini models, 5 hours"]["utilization"], 0.2)
        self.assertTrue(link.sign_out())
        self.assertFalse(link.connected())
        self.assertIn("isn't connected", self.say("Hello?")[1])

    def test_antigravity_goes_on_after_a_crash(self):
        self.connect("antigravity")
        self.say("My name is Ann", "antigravity:gemini-4-neon")
        kind, text = self.say("!text Half\n!cut")
        self.assertEqual(kind, "error")
        self.assertRegex(text, "^Antigravity doesn't answer. .*panic")
        self.assertEqual(self.say("Still there?"), ("text", "You said: Still there?"))
        self.assertIn("Ann", json.dumps(self.agy.requests[-1]["body"]["prompt"]))  # it's told again what was said, because nobody knows what it still has

    def test_antigravity_has_trouble(self):
        self.connect("antigravity")
        for name, said in (("plan used up", "Your quota will reset after 3h0m0s."), ("overloaded", "overloaded"), ("not allowed for this account", "Google doesn't let this account use Antigravity"),
                           ("signed out by Google", antigravity.AGAIN), ("sign-in expired", antigravity.AGAIN)):
            with self.subTest(name):
                self.agy.switches[name][0]()
                kind, text = self.say("Hello", "antigravity:gemini-4-neon")
                self.agy.switches[name][1]()
                self.assertEqual(kind, "error")
                self.assertIn(said, text)
        self.assertEqual(self.say("Hello again"), ("text", "You said: Hello again"))

    def test_antigravity_ends_early(self):
        self.connect("antigravity")
        self.say("!text A story\n!refuse", "antigravity:gemini-4-neon")
        self.assertEqual(self.last()[1], "Antigravity blocked this message. The model won't see it again.")

    def test_antigravity_reply_that_got_too_long(self):
        """It goes on in the same conversation, which it still has."""
        self.connect("antigravity")
        self.assertEqual(self.say("!text The first half\n!limit\n!next\n!text and the second", "antigravity:gemini-4-neon"), ("text", "and the second"))
        self.assertEqual(self.kinds(), ["user", "text", "notice", "text"])
        self.assertIn("reached the output limit", self.box.store.items(self.cid)[2]["data"]["text"])
        last = [r["body"] for r in self.agy.requests if "reached the output limit" in json.dumps(r["body"]["prompt"])]
        self.assertEqual((len(last), len(last[0]["prompt"])), (1, 1))  # nothing was told again

    def test_antigravity_summary_that_got_too_long(self):
        self.connect("antigravity")
        self.say("My name is Ann", "antigravity:gemini-4-neon")
        for end in (("limit",), ("refuse", "")):
            with self.subTest(end):
                before = self.box.chat(self.cid)["segment"]
                self.agy.script[:] = [[("text", "The user is called"), end]]
                self.engine.run(self.cid).summarize()
                self.until(lambda: self.kinds()[-1] == "error" and self.engine.run(self.cid).state == "idle")
                self.assertEqual({i["data"]["state"] for i in self.box.store.items(self.cid) if i["kind"] == "summary"}, {"failed"})
                self.assertEqual(self.box.chat(self.cid)["segment"], before)
                self.say("Go on")

    def test_antigravity_goes_on_without_what_was_blocked(self):
        self.connect("antigravity")
        self.say("My dog is Rex.", "antigravity:gemini-4-neon")
        self.say("My name is Ann.\n!refuse", "antigravity:gemini-4-neon")
        self.say("What did I say?")
        told = json.dumps(self.agy.requests[-1]["body"]["prompt"])
        self.assertEqual(("Rex" in told, "Ann" in told), (True, False))
        self.say("And now?")
        self.assertNotIn("Rex", json.dumps(self.agy.requests[-1]["body"]["prompt"]))  # only once

    def test_you_can_sign_in_again(self):
        """While the sign-in is refused, Connections says so and offers another one. Nobody is signed out for it, because it can be a mistake."""
        said = "%s's sign-in is over. Sign in again in Settings, under Connections."
        shown = lambda name: next((c["connected"], c["over"], c["problem"]) for c in self.links.shown() if c["id"] == name)
        for name, fake, state, model in (("claude", self.claude, "sign-in expired", "claude:claude-opus-5-6"), ("claude", self.claude, "signed out by Claude", "claude:claude-opus-5-6"),
                                         ("antigravity", self.agy, "sign-in expired", "antigravity:gemini-4-neon"), ("antigravity", self.agy, "signed out by Google", "antigravity:gemini-4-neon")):
            with self.subTest(state):
                link = self.connect(name)
                on, off = fake.switches[state]
                on()
                self.assertEqual(self.say("Hello", model)[1], said % link.name)
                self.assertEqual(shown(name), (True, True, said % link.name))
                if name == "claude":
                    self.links.look(name)  # its list of models says nothing about the sign-in
                    self.assertTrue(shown(name)[1])
                off()
                self.assertEqual(self.say("Hello")[0], "text")  # it was only for a moment
                self.assertEqual(shown(name), (True, False, ""))
                on()
                self.say("Hello")
                self.assertTrue(shown(name)[1])
                self.connect(name)  # signing in puts it right in the stand-in too
                self.until(lambda: shown(name) == (True, False, ""))
        self.connect("claude")
        self.claude.switches["overloaded"][0]()
        self.assertEqual((self.say("Hello", "claude:claude-opus-5-6")[0], shown("claude")), ("error", (True, False, "")))

    def test_a_port_is_free_again(self):
        link = self.links.all["claude"]
        self.claude.back = fake_claude_code.free_port()
        self.begin(link)
        link.cancel()
        self.until(lambda: not any(n.endswith("-sign-in") for n in self.docker.containers))

        def free():
            try:
                with socket.create_server(("127.0.0.1", self.claude.back)):
                    return True
            except OSError:
                return False
        self.until(free, 2)

    def test_antigravity_sign_in_denied(self):
        link = self.links.all["antigravity"]
        self.press(self.begin(link), "deny")
        self.until(lambda: link.shown().get("problem"))
        self.assertIn("access_denied", link.shown()["problem"])

    def test_antigravity_stop(self):
        self.connect("antigravity")
        self.engine.edit(self.cid, model="antigravity:gemini-4-neon")
        run = self.engine.run(self.cid)
        run.send("!text Long\n!wait 20\n!text text")
        self.until(lambda: self.kinds()[-1] == "text")
        run.stop()
        self.until(lambda: run.state == "idle")
        self.assertEqual(self.say("Next"), ("text", "You said: Next"))

    # -- Docker

    def test_docker_isnt_running(self):
        self.docker.switches["Docker isn't running"][0]()
        link = self.links.all["claude"]
        link.sign_in()
        self.until(lambda: link.shown().get("problem"))
        self.docker.switches["Docker isn't running"][1]()
        self.connect("claude")

    def test_nothing_can_be_downloaded(self):
        self.docker.switches["images can't be downloaded"][0]()
        link = self.links.all["antigravity"]
        link.sign_in()
        self.until(lambda: link.shown().get("problem"))
        self.assertIn("could not be downloaded", link.shown()["problem"])


class Runner(unittest.TestCase):
    """The one command that starts everything."""

    @unittest.skipIf(subprocess.run(["unshare", "--mount"] + (["--user", "--map-root-user"] if os.getuid() else []) + ["true"], capture_output=True).returncode, "this system doesn't let a program have its own mounts")
    def test_world(self):
        port = 20000 + os.getpid() % 5000 * 2
        world = subprocess.Popen([sys.executable, os.path.join(HERE, "world.py"), "--port", str(port)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(world.stdout.close)
        self.addCleanup(world.kill)
        said = ""
        while "Ctrl+C" not in said:
            line = world.stdout.readline()
            self.assertTrue(line, said)
            said += line
        key, data = re.search("key=(.+)", said)[1], re.search("Its data +(.+)", said)[1]

        def ask(path, body=None, at=port):
            request = urllib.request.Request("http://localhost:%d%s" % (at, path), None if body is None else json.dumps(body).encode(), {"X-Qubane-Key": key, "content-type": "application/json"})
            with urllib.request.urlopen(request, timeout=30) as r:
                return json.loads(r.read())

        def say(text):
            ask("/api/chats/%s/send" % cid, {"text": text})
            end = time.time() + 20
            while True:
                chat = ask("/api/chats/" + cid)
                if chat["chat"]["state"] == "idle" and chat["items"][-1]["kind"] != "user":
                    return chat["items"]
                self.assertLess(time.time(), end, chat)
                time.sleep(0.05)
        self.assertLessEqual({"claude", "antigravity", "anthropic"}, {c["id"] for c in ask("/api/state")["links"] if c["connected"]})
        for url in ("https://service.invalid/v1", "http://192.0.2.1/v1"):  # nothing gets out of this computer
            with self.assertRaises(urllib.error.HTTPError) as no:
                ask("/api/services", {"kind": "openai", "url": url, "key": "k"})
            self.assertIn("only reach this computer", no.exception.read().decode())
        cid = ask("/api/chats", {})["id"]
        items = say('!tool shell {"command": "echo made > /workspace/x; ls /; ls /home"}\n!next\n!text Made it.')
        self.assertEqual(items[-1]["data"]["text"], "Made it.")
        self.assertRegex(items[-2]["data"]["output"], r"(?s)archive.*shared.*workspace.*agent")
        self.assertEqual(ask("/api/chats/%s/list" % cid, {})["entries"], [["x", "file", 5]])
        ask("/switch", {"who": "Claude Code", "what": "plan used up", "on": True}, port + 1)
        self.assertIn("usage limit", say("Hello")[-1]["data"]["text"])
        end = time.time() + 10
        while not any("Hello" in r["what"] for r in ask("/state", at=port + 1)["requests"]):
            self.assertLess(time.time(), end)
            time.sleep(0.05)
        world.terminate()
        world.wait(20)
        self.assertFalse(os.path.exists(data))


if __name__ == "__main__":
    unittest.main()
