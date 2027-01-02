"""The connections to models: Anthropic's API, OpenAI's, and signing in with ChatGPT and Claude Code."""

import base64
import json
import os
import queue
import re
import shutil
import struct
import tempfile
import threading
import time
import types
import unittest
import urllib.parse
from unittest import mock

from qubane.engine import Engine
from qubane.links import Links, full_until, period
from qubane.program import Program
from qubane.sandbox import SandboxError
from qubane import llm
from qubane.llm import SEEN, Anthropic, ModelError, too_large, whole
from qubane.openai import ChatGPT, OpenAI
from qubane.schedule import when
from qubane.settings import Settings
from tests import test_chat
from tests.test_chat import END
from tests.fake_openai import FakeOpenAI

PNG = SEEN["data"]
wide = lambda *size: base64.b64encode(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + struct.pack(">II", *size) + b"\x08\x06\0\0\0").decode()  # only its header


def strict(body):
    """What Anthropic's API checks and Claude Code's connection doesn't."""
    calls = set()
    for n, m in enumerate(body["messages"]):
        assert m["role"] == ("user", "assistant")[n % 2], "turns must alternate"
        assert m["content"], "empty"
        results = [b["tool_use_id"] for b in m["content"] if b["type"] == "tool_result"]
        assert set(results) == calls and len(results) == len(calls), ("results", results, calls)
        assert all(b["type"] == "tool_result" for b in m["content"][:len(results)]), "results come first"
        calls = {b["id"] for b in m["content"] if b["type"] == "tool_use"}
        for b in m["content"]:
            assert b["type"] in ("text", "image", "tool_use", "tool_result", "thinking"), b["type"]
            assert b["type"] != "text" or b["text"].strip()
            assert not set(b) & {"phase", "end_turn", "back", "wake"}, set(b)
        assert m["role"] == "user" or m["content"][-1]["type"] != "thinking"
    assert not calls


def find(value, name):
    """All that has this name, anywhere inside."""
    if isinstance(value, dict):
        return [v for k, v in value.items() if k == name] + [f for v in value.values() for f in find(v, name)]
    return [f for v in value for f in find(v, name)] if isinstance(value, list) else []


class WithAnthropic(test_chat.Base):
    model = "anthropic:claude-opus-5-6"

    def start_engine(self, **changes):
        self.addCleanup(setattr, Anthropic, "home", Anthropic.home)
        Anthropic.home = self.claude.url
        super().start_engine(anthropic_url=self.claude.url, anthropic_key="sk", model=self.model, **changes)

    def tearDown(self):
        for r in self.claude.requests:
            if "x-qubane" not in r["headers"]:
                strict(r["body"])

    def test_a_conversation_with_tools(self):
        self.say("Hello", [("think", "Let me look."), ("tool", "shell", {"command": "ls"})], [("think", "Fine."), ("text", "Two files.")])
        self.assertEqual([k for k, _ in self.kinds()], ["user", "reasoning", "tool", "reasoning", "text"])
        first, second = self.claude.requests
        self.assertNotIn("x-qubane", first["headers"])
        self.assertEqual(first["headers"]["x-api-key"], "sk")
        self.assertEqual(second["body"]["model"], "claude-opus-5-6")
        blocks = second["body"]["messages"][1]["content"]
        self.assertEqual(blocks[0], {"type": "thinking", "thinking": "Let me look.", "signature": "c2ln"})  # it needs it back, unchanged
        self.assertEqual(second["body"]["system"][0]["cache_control"], {"type": "ephemeral", "ttl": "1h"})
        marked = [n for n, m in enumerate(second["body"]["messages"]) if any("cache_control" in b for b in m["content"])]
        self.assertEqual(marked, [0, 2])
        self.assertEqual(second["body"]["output_config"], {"effort": "high"})
        clean = lambda m: [{k: v for k, v in b.items() if k != "cache_control"} for b in m["content"]]
        self.assertEqual(clean(first["body"]["messages"][0]), clean(second["body"]["messages"][0]))
        self.assertEqual({k: first["body"][k] for k in ("system", "tools")}, {k: second["body"][k] for k in ("system", "tools")})

    def test_a_model_that_is_not_there_any_more(self):
        """New chats start with the newest of its kind, also one that is open and untouched. This one keeps what it has."""
        self.claude.models[:] = ["claude-opus-5-5", "claude-haiku-5-5"]
        self.engine.edit(self.cid, model="anthropic:claude-opus-5-5")
        self.settings.save({"model": "anthropic:claude-opus-5-5"})
        self.engine.links.look("anthropic")
        self.say("Hello", [("text", "Hi")])
        new, model = self.engine.create(), lambda cid: self.engine.chat_info(self.box.chat(cid))["model"]
        self.assertEqual(model(new), "anthropic:claude-opus-5-5")
        self.claude.models[:] = ["claude-opus-5-6", "claude-haiku-5-5"]
        self.engine.links.look("anthropic")
        self.assertEqual([model(new), model(self.cid), model(self.engine.create())], ["anthropic:claude-opus-5-6", "anthropic:claude-opus-5-5", "anthropic:claude-opus-5-6"])
        self.assertIn("isn't offered any more", self.settings.replaced)

    def test_a_model_that_is_refused(self):
        self.claude.models[:] = ["claude-opus-5-6", "claude-opus-5-5"]
        self.engine.links.look("anthropic")
        self.engine.edit(self.cid, model="anthropic:claude-opus-5-5")
        self.settings.save({"model": "anthropic:claude-opus-5-5"})
        self.say("Hello", [("error", 404, "not_found_error", "model: claude-opus-5-5")])
        self.assertIn("doesn't have this model", self.items("error")[-1]["text"])
        self.assertEqual(self.settings.model, "anthropic:claude-opus-5-6")

    def test_the_default_of_1_0_0(self):
        """It wasn't written down. With chats from then, it stays."""
        self.engine.close()
        self.settings.save({"model": ""})
        Engine(self.box, self.engine.links).close()
        self.assertEqual(self.settings.model, "claude-opus-5-6")

    def test_how_long_the_cache_lasts(self):
        marks = lambda n=-1: {json.dumps(m) for m in find(self.claude.requests[n]["body"], "cache_control")}
        self.claude.script[:] = []
        self.say("Go", [("tool", "spawn_agent", {"title": "Look", "task": "Look it up", "access": "none"})], [("text", "Hm.")], [("text", "Hm.")], [("text", "Hm.")])
        kinds = {("You are a subagent" in json.dumps(r["body"]["system"]) or len(r["body"]["tools"]) < 6): {json.dumps(m) for m in find(r["body"], "cache_control")} for r in self.claude.requests}
        self.assertEqual(kinds, {False: {'{"type": "ephemeral", "ttl": "1h"}'}, True: {'{"type": "ephemeral"}'}})
        self.settings.save({"cache_anthropic": "5m"})
        self.say("Again", [("text", "Yes")])
        self.assertEqual(marks(), {'{"type": "ephemeral"}'})
        self.settings.save({"cache_anthropic": "1h"})
        link = self.engine.links.all["anthropic"]
        body = {"model": "claude-opus-5-6"}
        self.assertFalse(link.adapt(ModelError("invalid_request_error", "Something about throttling"), body))
        self.assertTrue(link.adapt(ModelError("invalid_request_error", "cache_control.ttl: Extra inputs are not permitted"), body))
        self.say("And again", [("text", "Yes")])
        self.assertEqual(marks(), {'{"type": "ephemeral"}'})

    def test_pictures_stay(self):
        """Claude Code remembers them itself. Here they have to go along each time, or the model no longer sees them."""
        self.say("Look", [("text", "A dot")], images=[{"type": "image/png", "data": PNG * 3}])
        self.say("And now?")
        self.assertIn(PNG * 3, json.dumps(self.body()["messages"][0]))

    def test_a_picture_that_is_too_large(self):
        """It would be refused with every later message as well, so the chat goes on without it."""
        said = "messages.0.content.1.image.source.base64.data: At least one of the image dimensions exceed max allowed size: 8000 pixels"
        no = [("error", 400, "invalid_request_error", said)]
        self.say("Look", no, [("text", "A long one")], images=[{"type": "image/png", "data": wide(1200, 9000)}, {"type": "image/png", "data": wide(1200, 7999)}])
        self.assertEqual((self.items("error"), self.items("text")[-1]["text"], len(self.claude.requests)), ([], "A long one", 2))
        self.say("And now?", [("text", "Still here")])
        for n in (1, 2):
            sent = json.dumps(self.body(n)["messages"])
            self.assertEqual((wide(1200, 9000) in sent, wide(1200, 7999) in sent, "[A picture of 1200 x 9000 pixels" in sent), (False, True, True))
        self.assertEqual(len(self.claude.requests), 3)
        self.say("Again", no)  # nothing else is too large, so it isn't asked forever
        self.assertIn("8000 pixels", self.items("error")[-1]["text"])

    def test_a_complete_call_runs_even_at_the_output_limit(self):
        real = self.engine.links.stream

        def limited(*a, **k):
            for ev in real(*a, **k):
                yield dict(ev, delta={"stop_reason": "max_tokens"}) if ev["type"] == "message_delta" and len(self.claude.requests) == 1 else ev
        with mock.patch.object(self.engine.links, "stream", side_effect=limited):
            self.say("Go", [("tool", "shell", {"command": "ls"})], [("text", "ok")])
        self.assertEqual(self.box.did, ["ls"])

    def test_what_a_model_refuses_is_left_out(self):
        self.engine.edit(self.cid, effort="max")
        self.say("Hi", [("error", 400, "invalid_request_error", "This model does not support effort level 'max'.")], [("text", "Hello")])
        self.assertEqual([b["body"]["output_config"]["effort"] for b in self.claude.requests], ["max", "xhigh"])
        self.assertIn("Extra high", self.items("notice")[0]["text"])
        self.say("Again")
        self.assertEqual((self.body()["output_config"]["effort"], len(self.claude.requests)), ("xhigh", 3))
        self.say("Old", [("error", 400, "invalid_request_error", "adaptive thinking is not supported on this model")], [("text", "Hello")])
        self.assertEqual(self.body()["thinking"], {"type": "enabled", "budget_tokens": 32000})
        self.assertNotIn("output_config", self.body())

    def test_stop(self):
        self.claude.script[:] = [[("text", "Half a"), ("wait", 20), ("text", "never")]]
        self.run_.send("Go")
        self.until(lambda: self.items("text"))
        t = time.time()
        self.run_.stop(wait=5)
        self.assertLess(time.time() - t, 4)
        self.say("Go on")
        self.assertIn("Half a", json.dumps(self.body()["messages"][1]))

    def until(self, what, seconds=10):
        end = time.time() + seconds
        while not what():
            self.assertLess(time.time(), end)
            time.sleep(0.01)

    def test_a_stopped_reply_costs_what_it_used(self):
        self.claude.usage = {"input_tokens": 1000000}
        self.claude.script[:] = [[("text", "y" * 4000), ("wait", 20)]]
        self.run_.send("Go")
        self.until(lambda: self.items("text"))
        time.sleep(0.3)
        self.run_.stop(wait=5)
        self.assertAlmostEqual(self.engine.chat_info(self.box.chat(self.cid))["cost"], 4 + 1000 * 20 / 1e6, 2)

    def test_stop_while_it_waits_to_try_again(self):
        self.claude.script[:] = [[("error", 529, "overloaded_error", "busy")]] * 9
        with mock.patch.object(Anthropic, "waits", (30,)):
            self.run_.send("Go")
            self.until(lambda: self.claude.requests)
            time.sleep(0.2)
            t = time.time()
            self.run_.stop(wait=5)
        self.assertLess(time.time() - t, 4)

    def test_summary(self):
        self.say("Hi", [("tool", "shell", {"command": "ls"})], [("text", "Done")])
        self.claude.script[:] = [[("tool", "shell", {"command": "x"})], [("text", "The summary.")]]
        self.run_.summarize()
        self.wait()
        self.assertEqual(self.body()["tool_choice"], {"type": "none"})
        self.say("Next")
        self.assertIn("The summary.", json.dumps(self.body()["messages"][0]))

    def test_too_long_for_a_local_server(self):
        """llama.cpp speaks like Anthropic as well, but says this in its own words."""
        self.say("One", [("text", "Hello")])
        self.say("Two", [("error", 400, "exceed_context_size_error", "request (9842 tokens) exceeds the available context size (9259 tokens), try increasing it")], [("text", "What happened so far.")], [("text", "Two it is")])
        self.assertEqual(([k for k, _ in self.kinds()][-2:], self.items("error")), (["summary", "text"], []))

    def test_changing_the_connection_in_a_chat(self):
        other = FakeOpenAI()
        self.addCleanup(other.close)
        self.settings.save({"openai_url": other.url + "/v1", "openai_key": "key"})
        other.script[:] = [[("think", "Hm"), ("tool", "shell", {"command": "date"})], [("text", "Noon")], [("text", "Still noon")]]
        self.say("Hi", [("think", "A thought"), ("tool", "shell", {"command": "ls"})], [("text", "Two")])
        self.engine.edit(self.cid, model="openai:gpt-6.2-sol")
        self.say("What time is it?")
        self.assertEqual(self.items("text")[-1]["text"], "Noon")
        kept = [i["type"] for i in other.requests[-1]["body"]["input"]]
        self.assertEqual(kept, ["message", "function_call", "function_call_output", "message", "message", "reasoning", "function_call", "function_call_output"])
        self.engine.edit(self.cid, model=self.model)
        self.say("And you?")
        self.assertEqual(sum(b["type"] == "thinking" for m in self.body()["messages"] for b in m["content"]), 1)  # its own, not the other's
        self.engine.edit(self.cid, model="claude-opus-5-6")
        self.say("And Claude Code?")
        self.assertEqual(self.claude.requests[-1]["headers"]["x-qubane"], "chat")
        self.assertFalse({"kept", "thinking", "reasoning"} & {b["type"] for m in self.body()["messages"] for b in m["content"]})
        self.assertNotIn("phase", json.dumps(self.body()["messages"]))
        self.assertEqual(other.refuse, [])

    # -- spending limits

    def limit(self, dollars, every="day"):
        self.settings.save({"limit_anthropic": dollars, "period_anthropic": every})

    def paid(self, name="anthropic"):
        return round(self.box.store.paid(name, ""), 6)

    def test_the_spending_limit(self):
        self.claude.usage = {"input_tokens": 700000}  # 2.80 dollars
        self.say("One", [("text", "Hi")])
        self.assertEqual(round(self.paid(), 2), 2.8)  # counted without a limit too
        self.limit(5)
        self.say("Two", [("text", "Still fine")])
        self.assertEqual((self.items("error"), round(self.engine.links.limit(self.engine.links.all["anthropic"])["spent"], 2)), ([], 5.6))
        self.say("Three", [("text", "NEVER")])
        e = self.items("error")[0]
        self.assertRegex(e["text"], r"^Your spending limit for the Anthropic API is reached: \$5 a day\. It starts again on \w+ at 00:00\. You can change it in Settings, under Connections\.$")
        self.assertEqual((e["retry"], len(self.claude.requests)), (True, 2))
        for wrong in (lambda: self.engine.links.ask(self.model, "x", "y"), lambda: list(self.engine.links.stream({"model": self.model}, "x"))):
            with self.assertRaises(ModelError) as c:
                wrong()
            self.assertEqual(c.exception.kind, "spending_limit")
        self.limit(20)
        self.claude.script[:] = [[("text", "On it goes.")]]
        self.run_.retry()
        self.wait()
        self.assertEqual(self.items("text")[-1]["text"], "On it goes.")

    def test_everything_that_is_paid_counts(self):
        self.claude.models.append("claude-haiku-5-5")
        self.engine.links.look("anthropic")
        self.settings.save({"title_model": "anthropic:claude-haiku-5-5"})
        self.say("Hello", [("text", "Hi")])
        title = (5 * .1 + 5 * .5) / 1e6
        self.until(lambda: self.paid() > 0.0044 + title / 2)  # the title comes beside the reply
        self.assertAlmostEqual(self.paid(), (1000 * 4 + 20 * 20) / 1e6 + title, 6)
        before = self.paid()
        self.engine.links.ask("anthropic:claude-haiku-5-5", "You read one web page", "What does it cost?")
        self.assertAlmostEqual(self.paid() - before, (9000 * .1 + 20 * .5) / 1e6, 6)
        before = self.paid()
        self.claude.script[:] = [[("text", "The summary.")]]
        self.run_.summarize()
        self.wait()
        self.assertAlmostEqual(self.paid() - before, .0044, 6)
        before = self.paid()
        self.say("Hello", [("text", "y" * 4000), ("cut",)])  # what was read and written until then
        self.assertAlmostEqual(self.paid() - before, (1000 * 4 + 1000 * 20) / 1e6, 6)
        before = self.paid()
        with mock.patch.object(Anthropic, "waits", (0,)):
            self.say("Again", [("cut",)], [("text", "Hi")])  # before it said anything, so it's tried again
        self.assertAlmostEqual(self.paid() - before, .004 + .0044, 6)
        self.assertAlmostEqual(self.box.store.cost(self.cid), self.paid() - (9000 * .1 + 20 * .5) / 1e6, 4)
        self.engine.edit(self.cid, model="claude-opus-5-6")  # a plan costs nothing
        before = self.paid()
        self.say("And Claude Code?", [("text", "Hi")])
        self.assertEqual(self.paid(), before)

    def test_subagents_at_the_spending_limit(self):
        self.claude.usage = {"input_tokens": 250000}  # a dollar each
        self.claude.others.update({"T%d" % n: [[("wait", 0.5), ("text", "Done %d." % n)], [("text", "NEVER")]] for n in range(4)})
        self.limit(6)
        self.say("Go", [("tool", "spawn_agent", {"title": "T%d" % n, "task": "Do T%d" % n, "access": "none"}) for n in range(4)], [("text", "I wait.")], [("text", "NEVER")])
        self.until(lambda: self.run_.state == "idle" and self.items("error"))
        self.assertEqual((round(self.paid(), 2), len(self.claude.theirs), len(self.claude.requests)), (6, 4, 2))
        self.assertIn("spending limit", self.items("error")[0]["text"])
        self.assertIn("Done 3.", json.dumps(self.box.store.sent(self.cid, 0)))  # nothing of theirs is lost

    def test_persistent_mode_waits_for_the_spending_limit(self):
        self.claude.usage = {"input_tokens": 700000}
        self.engine.edit(self.cid, persistent=True)
        self.limit(2.5)
        self.claude.script[:] = [[("tool", "shell", {"command": "ls"})], *END("All done.")]
        self.run_.send("Go")
        self.wait("resting")
        self.assertRegex(self.items("notice")[0]["text"], r"It starts again on \w+ at 00:00\. .* The model goes on by itself when it starts again, or when you change it\.$")
        self.engine.links_changed()  # nothing that matters here
        time.sleep(0.3)
        self.assertEqual((self.run_.state, len(self.claude.requests), len(self.items("notice"))), ("resting", 1, 1))
        self.limit(0)
        self.engine.links_changed()  # as the page's server does after saving
        self.wait(seconds=3)
        self.assertEqual((self.items("text")[-1]["text"], self.items("error")), ("All done.", []))
        # and when the new day begins
        from qubane import links
        real, midnight = links.period, time.time() + 1.5
        self.limit(2.5)
        with mock.patch.object(links, "period", lambda every, now: (real(every, now)[0], midnight) if now < midnight else ("9999-01-01", midnight + 86400)):
            self.claude.script[:] = [*END("A new day.")]
            self.run_.send("More")
            self.wait("resting")
            self.wait(seconds=6)
        self.assertGreater(time.time(), midnight)
        self.assertEqual(self.items("text")[-1]["text"], "A new day.")
        self.claude.script[:] = []
        self.run_.send("And more")
        self.wait("resting")
        self.run_.stop(wait=3)
        self.assertEqual((self.run_.state, self.items("error")), ("idle", []))
        self.run_.send("And more")
        self.wait("resting")
        self.engine.edit(self.cid, persistent=False)
        self.wait(seconds=3)
        self.assertIn("spending limit", self.items("error")[-1]["text"])

    def test_what_changes_just_before_the_rest(self):
        """Nothing would wake it any more, and the limit can be for a month."""
        self.claude.usage = {"input_tokens": 700000}
        self.limit(2.5, "month")
        self.say("One", [("text", "Hi")])
        real = self.engine.links.explain
        for change in (lambda: (self.limit(0), self.engine.links_changed()), lambda: self.engine.edit(self.cid, persistent=False)):
            self.limit(2.5, "month")
            self.engine.edit(self.cid, persistent=True)
            self.claude.script[:] = [*END("On it goes.")]
            with mock.patch.object(self.engine.links, "explain", side_effect=lambda e: (self.run_.state == "thinking" and change(), real(e))[1]):
                self.run_.send("Two")
                self.wait(seconds=3)
        self.assertEqual(self.items("text")[-1]["text"], "On it goes.")
        self.assertIn("spending limit", self.items("error")[-1]["text"])

    def test_a_price_that_is_not_known(self):
        self.engine.edit(self.cid, model="anthropic:claude-new-9")
        self.say("Hi", [("text", "Hello")])
        self.assertEqual(self.items("error"), [])  # without a limit it doesn't matter
        self.limit(5)
        self.say("Hi", [("text", "NEVER")])
        self.assertIn("doesn't know the price of claude-new-9", self.items("error")[0]["text"])

    def test_a_connection_that_is_gone(self):
        self.engine.edit(self.cid, model="openai:gpt-6.2-sol")
        self.say("Hi")
        self.assertIn("OpenAI API isn't connected", self.items("error")[0]["text"])

    def test_who_writes_the_title(self):
        """The chat's own model, unless you chose another one or none."""
        self.claude.models.append("claude-haiku-5-5")
        self.engine.links.look("anthropic")
        own = self.model.partition(":")[2]
        for choice, wanted in (("", own), ("anthropic:claude-haiku-5-5", "claude-haiku-5-5"), ("none", None)):
            self.claude.titles.clear()
            self.settings.save({"title_model": choice})
            self.cid = self.engine.create()
            self.engine.edit(self.cid, model=self.model)
            self.say("Hello there")
            if wanted:
                self.until(lambda: self.claude.titles)
                self.assertEqual((self.claude.titles[0]["model"], self.claude.titles[0]["thinking"]), (wanted, {"type": "disabled"}))
            else:
                time.sleep(0.3)
                self.assertEqual((self.claude.titles, self.box.chat(self.cid)["title"]), ([], "Hello there"))


class WithOpenAI(test_chat.Base):
    model = "openai:gpt-6.2-sol"

    def start_engine(self, **changes):
        self.ai = FakeOpenAI()
        self.addCleanup(self.ai.close)
        self.addCleanup(setattr, OpenAI, "home", OpenAI.home)
        OpenAI.home = self.ai.url + "/v1"
        self.data_settings(**changes)

    def data_settings(self, **changes):
        from qubane.engine import Engine
        self.settings = Settings(self.data, openai_url=OpenAI.home, openai_key="key", model=self.model, **changes)
        self.box = self.box_class(self.settings)
        self.engine = Engine(self.box, Links(self.settings))
        self.engine.links.look("openai")

    def tearDown(self):
        self.assertEqual(self.ai.refuse, [])

    def ask_ai(self, text, *script, **options):
        self.ai.script[:] = script
        self.run_.send(text, **options)
        self.wait()

    def sent(self, n=-1):
        return self.ai.requests[n]["body"]

    def test_a_conversation_with_tools(self):
        self.ask_ai("Hello", [("think", "First part|Second part"), ("text", "I'll look."), ("tool", "shell", {"command": "ls -la /workspace"}), ("tool", "shell", {"command": "date"})], [("text", "Two files.")],
                    images=[{"type": "image/png", "data": PNG}])
        self.assertEqual([k for k, _ in self.kinds()], ["user", "reasoning", "text", "tool", "tool", "text"])
        self.assertEqual(self.items("reasoning")[0]["text"], "First part\n\nSecond part")
        self.assertEqual(self.box.did, ["ls -la /workspace", "date"])
        first, second = self.sent(0), self.sent(1)
        self.assertEqual(first["reasoning"], {"effort": "high", "summary": "auto"})
        self.assertEqual(first["prompt_cache_key"], "qubane-" + self.cid)
        self.assertEqual(second["input"][:len(first["input"])], first["input"])  # so it comes from the cache
        self.assertEqual([i["type"] for i in second["input"]], ["message", "reasoning", "message", "function_call", "function_call", "function_call_output", "function_call_output"])
        self.assertEqual(second["input"][1], {"type": "reasoning", "summary": [{"type": "summary_text", "text": "First part"}, {"type": "summary_text", "text": "Second part"}], "encrypted_content": "secret First part|Second part"})
        self.assertEqual(second["input"][2]["phase"], "final_answer")
        self.assertIn("data:image/png;base64," + PNG, json.dumps(first["input"][0]))
        info = self.engine.chat_info(self.box.chat(self.cid))
        self.assertEqual(info["tokens"], 1050)
        self.assertGreater(info["cost"], 2 * (300 * 2 + 600 * .1 + 100 * 2.5 + 50 * 10) / 1e6 - 1e-4)
        self.assertEqual(self.ai.asked[0]["model"], "gpt-6.2-sol")  # the title
        self.assertEqual(self.ai.asked[0]["reasoning"]["effort"], "low")

    def test_the_list_of_models(self):
        self.assertEqual([(m["id"], m["name"]) for m in self.engine.links.models()], [("openai:gpt-6.3-astra", "GPT-6.3 Astra"), ("openai:gpt-6.2-sol", "GPT-6.2 Sol"), ("openai:gpt-6-luna", "GPT-6 Luna"), ("openai:gpt-5.5", "GPT-5.5"), ("openai:o4-mini", "O4 Mini")])
        self.assertEqual(self.engine.links.room("openai:gpt-5.5"), 272000)
        self.assertEqual(self.engine.links.room("openai:unknown"), 1000000)

    def test_an_effort_it_does_not_have(self):
        self.engine.edit(self.cid, model="openai:gpt-5.5", effort="max")
        self.ask_ai("Hi", [("text", "Hello")])
        self.assertEqual(self.sent()["reasoning"]["effort"], "xhigh")
        self.assertIn("GPT-5.5 doesn't have the effort Max", self.items("notice")[0]["text"])
        self.ask_ai("Hi", [("text", "Hello")])
        self.assertEqual(len(self.items("notice")), 1)  # once is enough

    def test_several_chats_find_out_together_that_an_effort_is_missing(self):
        """Each of them only learns about what it sent itself, or the efforts below would be gone as well."""
        link, all_there, met = self.engine.links.all["openai"], threading.Barrier(4), threading.local()

        def adapt(e, body, real=link.adapt):
            if not hasattr(met, "it"):
                met.it = all_there.wait(5)
            return real(e, body)
        body = {"model": "gpt-5.5", "system": "s", "messages": [{"role": "user", "content": [{"type": "text", "text": "Hi"}]}], "output_config": {"effort": "max"}}
        with mock.patch.object(link, "adapt", adapt):
            threads = [threading.Thread(target=lambda: list(link.stream(body, ""))) for _ in range(4)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        self.assertEqual(link.learned["gpt-5.5"], {"efforts": ["max"]})
        self.assertEqual({r["reasoning"]["effort"] for r in self.ai.asked}, {"xhigh"})

    def test_what_is_only_true_for_some_models(self):
        self.ask_ai("Hi", [("text", "Hello")])
        self.assertNotIn("short summary", json.dumps(self.sent()))
        for model, times in (("claude:claude-opus-5-6", 1), ("other-abc123:anthropic/claude-sonnet-5.5", 1), ("anthropic:claude-fable-5-2", 1), ("claude:claude-haiku-5-5", 0), ("anthropic:claude-opus-5", 0), ("anthropic:claude-opus-4-8", 0)):
            self.engine.edit(self.cid, model=model)
            self.assertEqual(json.dumps(self.run_._request([])).count("short summary"), times, model)

    def test_a_longer_cache(self):
        self.settings.save({"title_model": "none"})
        self.ask_ai("Hi", [("text", "Hello")])
        self.assertNotIn("prompt_cache_options", self.sent())
        before = self.engine.chat_info(self.box.chat(self.cid))["cost"]
        self.settings.save({"cache_openai": "12h"})
        self.ask_ai("Hi", [("text", "Hello")])
        self.assertEqual(self.sent()["prompt_cache_options"], {"ttl": "12h"})
        self.assertGreater(self.engine.chat_info(self.box.chat(self.cid))["cost"], 2 * before)  # what is written costs more
        self.ai.asked.clear()
        self.engine.links.ask("openai:gpt-6-luna", "s", "One question, such as about a web page")
        self.assertNotIn("prompt_cache_options", self.ai.asked[0])
        self.ask_ai("Hi", [("error", 400, {"error": {"type": "invalid_request_error", "param": "prompt_cache_options.ttl", "message": "Unsupported value"}})], [("text", "Hello")])
        self.assertNotIn("prompt_cache_options", self.sent())
        self.assertEqual(self.items("error"), [])

    def test_without_summaries(self):
        no = {"error": {"type": "invalid_request_error", "param": "reasoning.summary", "code": "unsupported_value", "message": "Your organization must be verified to generate reasoning summaries."}}
        self.ask_ai("Hi", [("error", 400, no)], [("text", "Hello")])
        self.assertEqual(self.sent()["reasoning"], {"effort": "high"})
        self.assertEqual(self.items("error"), [])

    def test_reasoning_of_another_account(self):
        self.ask_ai("Hi", [("think", "Hm"), ("text", "Hello")])
        self.ask_ai("Again", [("error", 400, {"error": {"code": "invalid_encrypted_content", "message": "The encrypted content could not be verified."}})], [("text", "Yes")])
        self.assertNotIn("reasoning", [i["type"] for i in self.sent()["input"]])
        self.assertEqual(self.items("error"), [])

    def test_errors(self):
        for reply, said in ((("error", 429, {"error": {"code": "insufficient_quota", "message": "You exceeded your current quota."}}), "no credit left"),
                            (("error", 401, {"error": {"code": "invalid_api_key", "message": "Incorrect"}}), "didn't accept the key"),
                            (("error", 404, {"error": {"code": "model_not_found", "message": "The model does not exist"}}), "does not exist"),
                            (("error", 400, {"detail": "Something odd"}), "Something odd")):
            self.ask_ai("Hi", [reply])
            self.assertIn(said, self.items("error")[-1]["text"])
        self.ask_ai("Hi", [("text", "Half"), ("cut",)])
        self.assertIn("middle of a reply", self.items("error")[-1]["text"])
        self.ask_ai("Hi", [("text", "Half"), ("failed", {"code": "server_error", "message": "It broke"})])
        self.assertIn("It broke", self.items("error")[-1]["text"])
        with mock.patch.object(OpenAI, "waits", (0, 0)):
            self.ask_ai("Hi", [("failed", {"code": "server_error", "message": "It broke"})], [("error", 429, {"error": {"code": "rate_limit_exceeded", "message": "slow"}}, {"retry_after": "0.1"})], [("text", "There")])
        self.assertEqual(self.items("text")[-1]["text"], "There")

    def test_which_errors_can_pass(self):
        """More credit doesn't come by waiting. Being told to slow down passes, also in the middle of a stream."""
        with mock.patch.object(OpenAI, "waits", (0, 0)):
            for code in ("credit_balance_exhausted", "organization_usage_limit_exceeded", "organization_spend_limit_exceeded", "project_spend_limit_exceeded", "api_key_spend_limit_exceeded", "a_new_limit"):
                before = len(self.ai.requests)
                self.ask_ai("Hi", [("error", 429, {"error": {"code": code, "type": "insufficient_quota", "message": "Nothing left"}})])
                self.assertIn("no credit left", self.items("error")[-1]["text"])
                self.assertEqual(len(self.ai.requests), before + 1, code)
            self.ask_ai("Hi", [("failed", {"code": "slow_down", "message": "Temporary limit."})], [("text", "There")])
            self.assertEqual(self.items("text")[-1]["text"], "There")
            self.ask_ai("Hi", [("failed", {"code": "something_new", "message": "All of what it says."})])
            self.assertEqual(self.items("error")[-1]["text"], "All of what it says.")

    def test_much_too_long(self):
        """Even the request for a summary doesn't fit, so it's made from less."""
        for n in range(6):
            self.ask_ai("Message %d " % n + "x" * 3000, [("tool", "shell", {"command": "ls"})], [("text", "Answer %d" % n)])
        self.ai.most = 9000
        self.ask_ai("The last one", [("text", "A summary.")], [("text", "Here I am")])
        self.assertEqual(self.items("error"), [])
        self.assertEqual(self.items("text")[-1]["text"], "Here I am")
        self.assertIn("oldest part isn't here", json.dumps(self.ai.requests[-2]["body"]["input"]))
        self.assertIn("The last one", json.dumps(self.sent()["input"]))

    def test_a_smaller_model_gets_the_summary_of_the_larger(self):
        self.ai.usage = {"input_tokens": 500000, "output_tokens": 10}
        self.ask_ai("Hi", [("text", "Hello")])
        self.ai.usage = {"input_tokens": 1000, "output_tokens": 10}
        self.engine.edit(self.cid, model="openai:gpt-5.5")
        self.ask_ai("And now?", [("text", "The summary.")], [("text", "Yes")])
        self.assertEqual([r["body"]["model"] for r in self.ai.requests], ["gpt-6.2-sol", "gpt-6.2-sol", "gpt-5.5"])
        self.assertEqual(self.items("text")[-1]["text"], "Yes")

    def test_an_unfinished_summary_changes_nothing(self):
        self.ask_ai("Remember the number 7", [("text", "I do")])
        self.ai.script[:] = [[("text", "The user"), ("incomplete",)]]
        self.run_.summarize()
        self.wait()
        self.assertIn("didn't finish the summary", self.items("error")[0]["text"])
        self.ask_ai("Which one?", [("text", "7")])
        self.assertIn("Remember the number 7", json.dumps(self.sent()["input"]))

    def test_stop_before_it_answers(self):
        self.ai.slow = 15
        self.run_.send("Go")
        end = time.time() + 5
        while not self.ai.requests and time.time() < end:
            time.sleep(0.01)
        t = time.time()
        self.run_.stop(wait=5)
        self.assertLess(time.time() - t, 4)

    def test_no_answer_at_all_is_not_asked_again(self):
        self.ai.slow = 15
        real = OpenAI._open
        with mock.patch.object(OpenAI, "_open", lambda s, m, p, b=None, timeout=1, hold=None: real(s, m, p, b, 1, hold)):
            self.ask_ai("Go")
        self.assertIn("didn't answer in time", self.items("error")[0]["text"])
        self.assertEqual(sum(bool(r["body"].get("tools")) for r in self.ai.requests), 1)

    def test_refused_reasoning_is_not_sent_again(self):
        self.ask_ai("Hi", [("think", "Old"), ("text", "Hello")])
        no = ("error", 400, {"error": {"code": "invalid_encrypted_content", "message": "The encrypted content could not be verified."}})
        self.ask_ai("Again", [no], [("think", "New"), ("tool", "shell", {"command": "ls"})], [("text", "Yes")])
        self.assertEqual(len(self.ai.requests), 4)
        self.assertEqual([i["encrypted_content"] for i in self.sent()["input"] if i["type"] == "reasoning"], ["secret New"])
        self.settings.save({"openai_key": "other"})  # another account: not even tried
        self.ai.good.add("other")
        self.ask_ai("And now?", [("text", "Fine")])
        self.assertNotIn("reasoning", [i["type"] for i in self.sent()["input"]])

    def test_no_efforts_at_all(self):
        no = ("error", 400, {"error": {"param": "reasoning.effort", "code": "unsupported_parameter", "message": "Unsupported parameter: 'reasoning.effort' is not supported with this model."}})
        self.ask_ai("Hi", [no], [("text", "Hello")])
        self.assertEqual((len(self.ai.requests), self.sent()["reasoning"], self.items("notice")), (2, {"summary": "auto"}, []))

    def test_stop(self):
        self.ai.script[:] = [[("text", "Half a sentence", "stay")]]
        self.run_.send("Go")
        end = time.time() + 5
        while not self.items("text") and time.time() < end:
            time.sleep(0.01)
        t = time.time()
        self.run_.stop(wait=5)
        self.assertLess(time.time() - t, 4)
        self.ask_ai("Go on", [("text", "Yes")])

    def test_a_reply_that_breaks_off_costs_something(self):
        """OpenAI only tells at the end what it used, so it's worked out roughly."""
        self.ask_ai("x" * 40000, [("text", "y" * 4000), ("cut",)])
        first = self.box.store.paid("openai", "")
        self.assertTrue(10000 * 2 / 1e6 < first - 1000 * 10 / 1e6 < 25000 * 2 / 1e6, first)
        self.assertAlmostEqual(self.box.store.cost(self.cid), first, 3)
        self.ask_ai("Go", [("text", "Hello")])
        before = self.box.store.paid("openai", "")
        self.ask_ai("On", [("text", "y" * 4000), ("cut",)])  # what came before is from the cache
        self.assertLess(self.box.store.paid("openai", "") - before - 0.01, first / 5)

    def test_a_subagent_with_another_model(self):
        self.settings.save({"agent_models": ["", "openai:gpt-6-luna"]})
        self.ask_ai("Go", [("tool", "spawn_agent", {"title": "Look it up", "task": "Look", "access": "none", "model": "openai:gpt-6-luna"})])
        end = time.time() + 10
        while not any(r["body"]["model"] == "gpt-6-luna" for r in self.ai.requests) and time.time() < end:
            time.sleep(0.05)
        self.assertTrue(any(r["body"]["model"] == "gpt-6-luna" for r in self.ai.requests))
        time.sleep(0.5)
        self.wait()


class Elsewhere(test_chat.Base):
    """What you wrote for one service never goes to another one that you didn't choose for it. Claude Code is always there, and chosen for new chats."""

    def setUp(self):
        super().setUp()
        self.ai = FakeOpenAI()
        self.addCleanup(self.ai.close)
        self.links = self.engine.links
        self.sid = self.links.set_service("openai", "Box", self.ai.url, "key")
        self.links.look(self.sid)
        self.model = self.sid + ":gpt-6.2-sol"
        self.engine.edit(self.cid, model=self.model)

    def remove(self):
        self.links.remove_service(self.sid)
        self.engine.links_changed()

    def tell(self, text, *script):
        self.ai.script[:] = script
        self.run_.send(text)
        self.wait()

    def heard(self):
        """All that Claude Code was asked."""
        return json.dumps([self.claude.requests, self.claude.titles, self.claude.reads])

    def test_removed_during_the_first_reply(self):
        self.ai.script[:] = [[("text", "Well."), ("wait", 1), ("tool", "shell", {"command": "ls"})], [("text", "never")]]
        self.run_.send("A secret")
        self.until(lambda: self.items("text"))
        self.remove()
        self.wait()
        self.assertIn("was removed. Choose another model", self.items("error")[-1]["text"])
        self.assertEqual(self.box.store.chat(self.cid)["model"], self.model)
        self.assertNotIn("A secret", self.heard())

    def test_a_first_message_that_failed(self):
        self.tell("A secret", [("error", 400, {"error": {"message": "No", "type": "invalid_request_error", "param": None, "code": None}})])
        item = next(i["id"] for i in self.box.store.items(self.cid) if i["kind"] == "user")
        self.remove()
        self.run_.retry()
        self.wait()
        self.assertIn("was removed", self.items("error")[-1]["text"])
        self.run_.rewind(item)  # taken back, but it was sent
        self.engine.links_changed()
        self.assertEqual(self.box.store.chat(self.cid)["model"], self.model)
        self.assertNotIn("A secret", self.heard())

    def test_a_scheduled_task(self):
        """Its text was written for the model of its chat, also when nothing was said there yet."""
        self.engine.schedule.make(self.cid, {"name": "Look", "prompt": "A secret", "every": 60, "new_chat": True}, "you")
        self.remove()
        self.assertEqual(self.box.store.chat(self.cid)["model"], self.model)
        copy = self.engine.copy_chat(self.cid, "Look")
        self.engine.links_changed()
        self.assertEqual(self.box.store.chat(copy)["model"], self.model)

    def test_a_chat_without_a_model_of_its_own(self):
        """It has the one for new chats, and keeps it from the first message on: that one changes when its connection is gone."""
        self.settings.save({"model": self.model})
        self.cid = self.box.create("Of the command line")
        self.tell("A secret", [("text", "Yes")])
        self.assertEqual(self.box.store.chat(self.cid)["model"], self.model)
        self.box.store.update(self.cid, model="")  # one from before that
        self.engine.close()
        self.start_engine()
        self.remove_here()
        self.assertTrue(self.settings.model.startswith("claude:"), self.settings.model)
        self.say("Another secret")
        self.assertIn("was removed", self.items("error")[-1]["text"])
        self.assertNotIn("secret", self.heard())

    def remove_here(self):
        """After a restart."""
        self.links = self.engine.links
        self.links.remove_service(self.sid)
        self.links.settle()
        self.engine.links_changed()

    def test_the_model_before_writes_a_summary_without_what_came_since(self):
        other = FakeOpenAI()
        self.addCleanup(other.close)
        small = self.links.set_service("openai", "Small", other.url, "key")
        self.tell("Hi", [("tool", "shell", {"command": "ls"})], [("text", "Hello")])
        self.engine.edit(self.cid, model=small + ":gpt-5.5")
        full = [("error", 400, {"error": {"message": "Your input exceeds the context window of this model.", "type": "invalid_request_error", "param": "input", "code": "context_length_exceeded"}})]
        other.script[:] = [full, [("text", "Fine")]]
        self.tell("A secret", [("text", "The summary.")])
        self.assertIn("Write a summary", json.dumps(self.ai.requests[-1]["body"]))
        self.assertNotIn("A secret", json.dumps(self.ai.requests[-1]["body"]))
        last = json.dumps(other.requests[-1]["body"]["input"])
        self.assertIn("The summary.", last)
        self.assertIn("A secret", last)
        self.assertEqual((self.items("error"), self.items("text")[-1]["text"], self.ai.refuse + other.refuse), ([], "Fine", []))

    def test_the_default_of_subagents_is_gone(self):
        """Then it's the chat's own model, and not the next one of the list."""
        self.settings.save({"agent_models": [self.model, "claude:claude-opus-5-6"]})
        self.remove()
        self.assertEqual(self.settings.agent_models, ["", "claude:claude-opus-5-6"])


class Conversations(unittest.TestCase):
    text = staticmethod(lambda t: {"type": "text", "text": t})

    def test_mending(self):
        call = {"type": "tool_use", "id": "a", "name": "shell", "input": {}}
        got = whole([{"role": "user", "content": [self.text("Hi")]}, {"role": "user", "content": [self.text(" ")]},
                     {"role": "assistant", "content": [{"type": "kept", "by": "x", "block": {}}, dict(call, id="wrong"), call]},
                     {"role": "user", "content": [self.text("note"), {"type": "tool_result", "tool_use_id": "a", "content": "ok"}, {"type": "tool_result", "tool_use_id": "old", "content": "late"}]},
                     {"role": "assistant", "content": [{"type": "kept", "by": "x", "block": {}}]}, {"role": "user", "content": [self.text("Bye")]}], "x")
        self.assertEqual([m["role"] for m in got], ["user", "assistant", "user", "assistant", "user"])
        self.assertEqual([b["type"] for b in got[1]["content"]], ["kept", "text", "tool_use"])
        self.assertEqual(got[2]["content"][0], {"type": "tool_result", "tool_use_id": "a", "content": "ok"})
        self.assertIn("late", got[2]["content"][2]["text"])
        self.assertEqual(got[3]["content"], [self.text("(no reply)")])

    def test_names_of_calls_from_other_services(self):
        """Anthropic's API only takes letters, digits, _ and - in them."""
        rows = [{"role": "user", "content": [self.text("Hi")]}, {"role": "assistant", "content": [{"type": "tool_use", "id": "functions.shell:0", "name": "shell", "input": {"id": "a.b"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "functions.shell:0", "content": "ok"}]}]
        link = Anthropic(types.SimpleNamespace(anthropic_url=Anthropic.home, anthropic_key="k"))
        sent = link.translate({"model": "m", "system": "s", "max_tokens": 9, "messages": rows, "thinking": {}, "output_config": {"effort": "high"}})["messages"]
        self.assertEqual((sent[1]["content"][0]["id"], sent[1]["content"][0]["input"], sent[2]["content"][0]["tool_use_id"]), ("functions_shell_0", {"id": "a.b"}, "functions_shell_0"))

    def test_many_pictures(self):
        """The oldest go, in steps: most new pictures leave everything before them as it was."""
        turn = lambda n: [{"role": "user", "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "p%d" % n}}]}, {"role": "assistant", "content": [self.text("ok")]}]
        all_, same, before = [], 0, None
        for n in range(80):
            all_ += turn(n)
            now = json.dumps(whole(all_))
            left = now.count('"image"')
            self.assertTrue(min(n + 1, 10) <= left <= 20, (n, left))
            self.assertIn("p%d" % n, now)
            same += before is not None and now.startswith(before[:-1])
            before = now
        self.assertGreater(same, 70)

    def test_how_large_a_picture_is(self):
        webp = lambda kind, data: b"RIFF\0\0\0\0WEBPVP8" + kind + b"\0\0\0\0" + data
        jpeg = lambda kind: b"\xff\xd8\xff\xe0\0\x04ab\xff\xc4\0\x03a" + kind + struct.pack(">HBHH", 17, 8, 9000, 300)
        for name, data in (("PNG", base64.b64decode(wide(300, 9000))), ("GIF", b"GIF89a" + struct.pack("<HH", 300, 9000)), ("JPEG", jpeg(b"\xff\xc0")), ("progressive JPEG", jpeg(b"\xff\xff\xc2")),
                           ("WebP", webp(b" ", b"abc\x9d\x01\x2a" + struct.pack("<HH", 300, 9000))), ("lossless WebP", webp(b"L", b"\x2f" + struct.pack("<I", 299 | 8999 << 14))),
                           ("WebP with more", webp(b"X", b"\0" * 4 + (299).to_bytes(3, "little") + (8999).to_bytes(3, "little")))):
            with self.subTest(name):
                self.assertEqual([too_large(data), too_large(base64.b64encode(data).decode()), too_large(data, 9000)], [(300, 9000)] * 2 + [None])
                self.assertEqual([too_large(data[:n]) for n in range(len(data) - 1) if too_large(data[:n]) not in (None, (300, 9000))], [])  # cut off
        self.assertEqual([too_large(d) for d in (b"", b"\xff\xd8", b"\xff\xd8\xff", "%%%", "\u00e9", b"text", base64.b64decode(PNG))], [None] * 7)

    def test_large_pictures(self):
        big = [{"role": "user", "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "x" * (6 << 20)}}] * 6}]
        self.assertLessEqual(json.dumps(whole(big)).count('"image"'), 4)


class SignIn(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.ai = FakeOpenAI()
        self.addCleanup(self.ai.close)
        self.settings = Settings(tempfile.mkdtemp())
        with mock.patch.multiple(ChatGPT, issuer=self.ai.url, resource=self.ai.url + "/v1"):
            self.link = ChatGPT(self.settings)
        self.link.issuer, self.link.resource = self.ai.url, self.ai.url + "/v1"

    def go(self, client="oaiapp_1", **more):
        url = urllib.parse.urlsplit(self.link.sign_in("http://127.0.0.1:1184/auth/callback"))
        asked = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        self.ai.nonce = asked["nonce"]
        back = dict({"code": "c", "state": asked["state"]}, **({"client_id": client} if client else {}), **more)
        self.link.signed_in(urllib.parse.urlencode(back))
        return asked

    def test_the_whole_way(self):
        asked = self.go()
        self.assertEqual({k: asked[k] for k in ("client_id", "agent_name_hint", "redirect_uri", "response_type", "code_challenge_method", "scope")},
                         {"client_id": "dynamic_agent_client", "agent_name_hint": "Qubane", "redirect_uri": "http://127.0.0.1:1184/auth/callback", "response_type": "code", "code_challenge_method": "S256",
                          "scope": "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"})
        self.assertTrue(asked["ext_agent_host_id"].startswith("urn:uuid:"))
        self.assertEqual((self.link.connected(), self.link.account()), (True, "me@example.com"))
        self.assertEqual(oct(os.stat(self.link.file).st_mode & 0o777), "0o600")
        self.assertEqual([m["id"] for m in self.link.models()], ["gpt-6.2-sol", "gpt-6-luna"])
        self.assertEqual(self.link.models()[1]["efforts"], ["low", "high"])
        again = self.go(client=None)
        self.assertEqual((again["client_id"], again["ext_agent_host_id"], again["login_hint"]), ("oaiapp_1", asked["ext_agent_host_id"], "me@example.com"))
        self.assertNotIn("agent_name_hint", again)

    def test_wrong_ways_back(self):
        self.link.sign_in("http://127.0.0.1:1184/auth/callback")
        with self.assertRaisesRegex(ValueError, "isn't open"):
            self.link.signed_in("code=c&state=other&client_id=x")
        self.assertIsNotNone(self.link.waiting)  # someone else's guess doesn't end yours
        with self.assertRaisesRegex(ValueError, "didn't allow"):
            self.link.signed_in("error=access_denied&state=" + self.link.waiting["state"])
        self.go()
        with self.assertRaisesRegex(ValueError, "wasn't complete"):
            self.go(client="oaiapp_2")
        self.link.sign_in("http://127.0.0.1:1184/auth/callback")
        with self.assertRaisesRegex(ValueError, "doesn't belong"):
            self.link.signed_in("code=c&state=" + self.link.waiting["state"])  # with the nonce of an earlier one
        self.assertTrue(self.link.connected())

    def test_without_the_plan(self):
        self.ai.scope = "openid profile email"
        with self.assertRaisesRegex(ValueError, "may not use your ChatGPT plan"):
            self.go()
        self.assertFalse(self.link.connected())
        self.ai.scope += " chatgpt.tokens.use.direct"
        self.assertEqual(self.go(client=None)["prompt"], "consent")
        self.assertTrue(self.link.connected())

    def test_renewing(self):
        self.go()
        self.link._save(until=time.time() + 10)
        got = []
        threads = [threading.Thread(target=lambda: got.append(self.link.token())) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(set(got), {"access2"})  # only one of them renewed it
        self.ai.good = {"access3"}  # refused although it should still be good
        self.assertEqual(len(self.link.models()), 2)
        self.link._save(refresh_token="stolen", until=0)
        with self.assertRaises(ModelError) as e:
            self.link.models()
        self.assertIn("Sign in again", self.link.explain(e.exception))
        self.assertFalse(self.link.connected())
        self.assertEqual(ChatGPT(self.settings).have["client_id"], "oaiapp_1")

    def test_a_short_outage_keeps_you_signed_in(self):
        self.go()
        self.link._save(until=time.time() + 100)
        self.link.issuer = "http://127.0.0.1:9"
        self.assertEqual(self.link.token(), "access1")
        self.link._save(until=0)
        with self.assertRaises(ModelError) as e:
            self.link.token()
        self.assertEqual(e.exception.kind, "connection")
        self.assertTrue(self.link.connected())

    def test_signing_out(self):
        self.go()
        self.assertTrue(self.link.sign_out())
        self.assertEqual(self.ai.forms[-1], {"token": "refresh1", "token_type_hint": "refresh_token", "client_id": "oaiapp_1"})
        self.assertFalse(self.link.connected())
        self.assertNotIn("refresh1", open(self.link.file).read())


class OnThePage(test_chat.Web):
    """Only what is new here. Web's own tests run in test_chat."""

    def test_keys(self):
        ai = FakeOpenAI()
        self.addCleanup(ai.close)
        address = ai.url + "/v1"
        self.assertIn("missing", self.ask("POST", "/api/links/openai", {"url": "", "key": ""})[1]["error"])
        status, answer, _ = self.ask("POST", "/api/links/openai", {"url": address, "key": "wrong"})
        self.assertEqual((status, self.settings.openai_key), (502, ""))
        self.assertIn("didn't accept the key", answer["error"])
        status, answer, _ = self.ask("POST", "/api/links/openai", {"url": address, "key": "key"})
        self.assertEqual(status, 200, answer)
        self.assertNotIn('"key"', json.dumps(answer))
        self.assertTrue(next(link for link in answer["links"] if link["id"] == "openai")["connected"])
        self.assertIn("openai:gpt-6.2-sol", [m["id"] for m in answer["models"]])
        # the saved key doesn't go to another address
        other = FakeOpenAI()
        self.addCleanup(other.close)
        self.ask("POST", "/api/links/openai", {"url": other.url, "key": ""})
        self.assertEqual(self.settings.openai_url, address)
        self.assertEqual(self.ask("DELETE", "/api/links/openai")[0], 200)
        self.assertEqual((self.settings.openai_key, self.settings.openai_url), ("", "https://api.openai.com/v1"))

    def test_the_spending_limit_on_the_page(self):
        ai = FakeOpenAI()
        self.addCleanup(ai.close)
        self.addCleanup(setattr, OpenAI, "home", OpenAI.home)
        OpenAI.home = ai.url + "/v1"
        with mock.patch.dict("qubane.server.DEFAULTS", openai_url=OpenAI.home):
            shown = lambda answer: next(link for link in answer["links"] if link["id"] == "openai").get("limit")
            answer = self.ask("POST", "/api/links/openai", {"key": "key", "limit": None, "every": "day"})[1]
            self.assertEqual((shown(answer), self.settings.limit_openai), (None, 0))
            with mock.patch.object(OpenAI, "check", side_effect=ModelError("connection", "down")):  # only the limit, without the key
                answer = self.ask("POST", "/api/links/openai", {"key": "", "limit": 2.5, "every": "week"})[1]
            self.app.box.store.pay("openai", time.strftime("%Y-%m-%d"), 1)
            self.assertEqual({k: shown(answer)[k] for k in ("dollars", "every", "spent")}, {"dollars": 2.5, "every": "week", "spent": 0})
            self.assertEqual((Settings(self.data).limit_openai, Settings(self.data).period_openai, self.settings.openai_key), (2.5, "week", "key"))
            for wrong in ({"limit": 0}, {"limit": -1}, {"limit": "10"}, {"limit": True}, {"limit": 1e9}, {"limit": 5, "every": "year"}):
                self.assertEqual(self.ask("POST", "/api/links/openai", dict(wrong, key=""))[0], 400, wrong)
            answer = self.ask("POST", "/api/links/openai", {"key": "", "cache": "12h"})[1]  # nothing about the limit: it stays
            self.assertEqual((shown(answer)["dollars"], shown(answer)["spent"]), (2.5, 1))
            self.assertIsNone(shown(self.ask("POST", "/api/links/openai", {"key": "", "limit": None})[1]))
            self.assertEqual(self.ask("PATCH", "/api/settings", {"limit_openai": 7})[1]["settings"].get("limit_openai"), None)
            self.assertEqual(self.settings.limit_openai, 0)

    def test_a_chat_goes_on_with_a_new_key(self):
        self.ask("POST", "/api/links/anthropic", {"url": self.claude.url, "key": "old"})
        self.engine.edit(self.cid, model="anthropic:claude-opus-5-6", persistent=True)
        self.say("Go", [("error", 401, "authentication_error", "invalid x-api-key")])
        self.assertIn("goes on by itself after that", self.items("error")[0]["text"])
        self.claude.script[:] = [*END("On it goes.")]
        self.ask("POST", "/api/links/anthropic", {"key": "", "limit": None})  # not a new key
        self.ask("POST", "/api/links/anthropic", {"url": self.claude.url, "key": "new"})
        self.until(lambda: self.items("text"))
        self.wait()
        self.assertEqual((self.items("text")[-1]["text"], [e["retry"] for e in self.items("error")]), ("On it goes.", [False]))

    def test_a_chat_goes_on_with_another_model(self):
        for persistent, before in ((True, "idle"), (True, "stopped"), (False, "idle")):
            with self.subTest((persistent, before)):
                self.cid = self.engine.create()
                self.box.store.update(self.cid, talked=1)  # an untouched one could get another model now
                self.engine.edit(self.cid, title="T", model="other-abcdef:m", persistent=persistent)
                self.say("Go")
                self.assertIs("The model goes on by itself after that" in self.items("error")[-1]["text"], persistent)
                if before == "stopped":
                    self.run_.stop()
                self.claude.script[:] = [*END("On it goes.")]
                self.engine.edit(self.cid, model="other-abcdef:n")  # not there either
                self.assertEqual(self.run_.state, "idle")
                self.engine.edit(self.cid, model="claude:claude-opus-5-6")
                goes = persistent and before == "idle"
                self.assertIs(self.run_.state != "idle", goes)
                if goes:
                    self.until(lambda: self.items("text"))
                    self.wait()
                    self.assertEqual((self.items("text")[0]["text"], [e["retry"] for e in self.items("error")]), ("On it goes.", [False]))

    def test_keys_travel_encrypted(self):
        seen = []

        def look(link):
            seen.append(link.url)
            raise ModelError("connection", "no")
        with mock.patch.object(OpenAI, "check", look):
            for url in ("openrouter.ai/api/v1", "api.openai.com/v1", "http://api.openai.com", "localhost:11434", "192.168.1.5:8000/v1", "gpu-box:8000"):
                self.ask("POST", "/api/links/openai", {"url": url, "key": "key"})
        self.assertEqual(seen, ["https://openrouter.ai/api/v1", "https://api.openai.com/v1", "https://api.openai.com/v1", "http://localhost:11434", "http://192.168.1.5:8000/v1", "http://gpu-box:8000"])

    def test_a_key_that_a_service_repeats(self):
        key = "sk-very-secret-key"
        with mock.patch.object(OpenAI, "check", side_effect=ModelError("permission_error", "%s may not do this" % key)):
            said = self.ask("POST", "/api/services", {"kind": "openai", "url": "localhost:9", "key": key})[1]["error"]
        self.assertTrue("may not do this" in said and key not in said, said)

    def test_other_services(self):
        """Several of them, beside the companies' own, each with an address, key and models of its own."""
        one, two = FakeOpenAI(), FakeOpenAI()
        self.addCleanup(one.close)
        self.addCleanup(two.close)
        ids = lambda answer: [link["id"] for link in answer["links"] if link.get("other")]
        self.assertIn("address", self.ask("POST", "/api/services", {"kind": "openai", "url": "", "key": "key"})[1]["error"])
        self.assertIn("itself", self.ask("POST", "/api/services", {"kind": "openai", "url": "api.openai.com", "key": "key"})[1]["error"])
        status, answer, _ = self.ask("POST", "/api/services", {"kind": "openai", "url": one.url, "key": ""})
        self.assertEqual(status, 502)
        self.assertIn("wants a key", answer["error"])
        self.assertEqual(self.settings.services, [])
        self.ask("POST", "/api/links/openai", {"url": two.url + "/v1", "key": "key"})
        answer = self.ask("POST", "/api/services", {"kind": "openai", "name": " My  box ", "url": one.url, "key": "key"})[1]
        a, = ids(answer)
        answer = self.ask("POST", "/api/services", {"kind": "anthropic", "url": self.claude.url, "key": "key"})[1]
        b = ids(answer)[1]
        self.assertEqual([link["name"] for link in answer["links"] if link.get("other")], ["My box", self.claude.url.removeprefix("http://")])
        self.assertEqual({m["link"] for m in answer["models"]} & {a, b, "openai"}, {a, b, "openai"})
        self.assertNotIn('"key": "key"', json.dumps(answer))
        self.assertNotIn("services", answer["settings"])
        # each has a cache time of its own, which can be changed while the service is down
        self.assertEqual([link.get("cache") for link in answer["links"] if link["id"] not in ("claude", "chatgpt", "grok")], ["30m", "1h", "30m", "1h"])
        len(self.claude.requests)
        with mock.patch.object(Anthropic, "models", side_effect=ModelError("connection", "down")):
            answer = self.ask("POST", "/api/services/" + b, {"kind": "anthropic", "url": self.claude.url, "key": "", "cache": "5m"})[1]
        self.assertEqual([link["cache"] for link in answer["links"] if link["id"] in ("anthropic", b)], ["1h", "5m"])
        self.assertEqual(self.ask("POST", "/api/services/" + b, {"kind": "anthropic", "url": self.claude.url, "cache": "12h"})[0], 400)
        self.assertEqual(self.ask("POST", "/api/links/openai", {"url": two.url + "/v1", "key": "", "cache": "12h"})[0], 200)
        self.assertEqual((self.settings.cache_openai, self.settings.openai_key), ("12h", "key"))
        # a new name keeps the key, the id and the time, and an address of its own never gets the saved key
        self.assertEqual(self.ask("POST", "/api/services/" + a, {"kind": "openai", "name": "Box", "url": one.url, "key": ""})[0], 200)
        self.assertEqual([(s["id"], s["name"], s["key"]) for s in self.settings.services], [(a, "Box", "key"), (b, self.claude.url.removeprefix("http://"), "key")])
        self.assertIn("another address", self.ask("POST", "/api/services/" + a, {"kind": "openai", "url": two.url, "key": ""})[1]["error"])
        self.assertEqual(self.ask("POST", "/api/services/other-000000", {"kind": "openai", "url": two.url, "key": "key"})[0], 404)
        self.assertEqual(Links(Settings(self.data)).of(a + ":gpt-6.2-sol")[0].url, one.url)  # still there after a restart
        self.engine.edit(self.cid, model=b + ":claude-opus-5-6")
        self.say("Hello", [("text", "Hi.")])
        seen = self.claude.requests[-1]
        self.assertEqual((seen["body"]["model"], seen["headers"]["x-api-key"]), ("claude-opus-5-6", "key"))
        self.assertTrue(seen["headers"]["x-claude-code-session-id"])
        self.assertEqual({json.dumps(m) for m in find(seen["body"], "cache_control")}, {'{"type": "ephemeral"}'})  # 5 minutes, as chosen above
        self.assertEqual(self.engine.chat_info(self.box.chat(self.cid))["cost"], 0)  # its prices aren't known
        answer = self.ask("DELETE", "/api/links/" + b)[1]
        self.assertEqual(ids(answer), [a])
        self.assertEqual(self.ask("DELETE", "/api/links/" + b)[0], 404)
        self.assertEqual(self.settings.openai_key, "key")

    def test_coming_back_from_chatgpt(self):
        import http.client
        ai = FakeOpenAI()
        self.addCleanup(ai.close)
        link = self.app.links.all["chatgpt"]
        link.issuer, link.resource = ai.url, ai.url + "/v1"
        url = self.ask("POST", "/api/links/chatgpt/sign-in", {})[1]["url"]
        asked = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
        self.assertEqual(asked["redirect_uri"], "http://127.0.0.1:%d/auth/callback" % self.app.port)
        ai.nonce = asked["nonce"]

        def visit(state, host="127.0.0.1:%d" % self.app.port):
            c = http.client.HTTPConnection("127.0.0.1", self.app.port)
            c.request("GET", "/auth/callback?" + urllib.parse.urlencode({"code": "c", "state": state, "client_id": "oaiapp_9"}), headers={"Host": host, "Sec-Fetch-Site": "cross-site"})
            r = c.getresponse()
            return r.status, r.read().decode()
        self.assertEqual(visit(asked["state"], "evil.example")[0], 403)
        status, text = visit("guess")
        self.assertEqual(status, 400)
        self.assertIn("Signing in didn&#x27;t work", text)
        status, text = visit(asked["state"])
        self.assertEqual(status, 200, text)
        self.assertIn("signed in to ChatGPT", text)
        needs = re.findall(r'(?:href|src)="([^"]+)"', text)
        self.assertIn("/style.css", needs)
        for path in needs:  # the tab is at 127.0.0.1 and Qubane at localhost, so it has no cookie there
            c = http.client.HTTPConnection("127.0.0.1", self.app.port)
            c.request("GET", path, headers={"Host": "127.0.0.1:%d" % self.app.port, "Sec-Fetch-Site": "same-origin"})
            self.assertEqual(c.getresponse().status, 200, path)
        state = self.ask("GET", "/api/state")[1]
        self.assertIn("chatgpt:gpt-6.2-sol", [m["id"] for m in state["models"]])
        self.assertNotIn("access1", json.dumps(state))
        self.assertNotIn("refresh1", json.dumps(state))


for name in dir(test_chat.Web):  # those that Web has itself, not again
    if name.startswith("test_"):
        setattr(OnThePage, name, None)


class Names(unittest.TestCase):
    def links(self, **changes):
        import tempfile
        s = Settings(tempfile.mkdtemp(), **changes)
        links = Links(s)
        links.all["claude"] = types.SimpleNamespace(id="claude", name="Claude Code", connected=lambda: self.claude, direct=False, paid=False, account=lambda: "", limits=lambda m: {})
        return links

    claude = False

    def test_periods(self):
        at = lambda text: time.mktime(time.strptime(text, "%Y-%m-%d %H:%M:%S"))
        for every, now, first, until in (("day", "2026-12-31 23:59:59", "2026-12-31", "2027-01-01"), ("day", "2027-01-01 00:00:00", "2027-01-01", "2027-01-02"),
                                         ("week", "2026-12-27 23:59:59", "2026-12-21", "2026-12-28"), ("week", "2026-12-28 00:00:00", "2026-12-28", "2027-01-04"), ("week", "2027-01-01 12:00:00", "2026-12-28", "2027-01-04"),
                                         ("month", "2026-12-31 23:59:59", "2026-12-01", "2027-01-01"), ("month", "2027-02-01 00:00:00", "2027-02-01", "2027-03-01"), ("month", "2028-01-31 10:00:00", "2028-01-01", "2028-02-01")):
            self.assertEqual(period(every, at(now)), (first, at(until + " 00:00:00")), (every, now))
        now = at("2026-12-28 10:00:00")
        self.assertEqual([when(at(t), now) for t in ("2026-12-28 15:30:00", "2026-12-29 00:00:00", "2027-01-01 00:00:00", "2027-01-04 00:00:00")], ["at 15:30", "on Tuesday at 00:00", "on Friday at 00:00", "on 4 January at 00:00"])

    def test_when_the_clocks_change(self):
        os.environ["TZ"] = "Europe/Berlin"
        time.tzset()
        try:
            for day, hours in (("2027-03-28", 23), ("2027-10-31", 25)):
                began = time.mktime(time.strptime(day, "%Y-%m-%d"))
                self.assertEqual([(period("day", began + h * 3600)[0], period("day", began + h * 3600)[1] - began) for h in (0, hours - 1)], [(day, hours * 3600)] * 2)
        finally:
            del os.environ["TZ"]
            time.tzset()

    def test_which_window_a_plan_waits_for(self):
        full = lambda n, part=1.0: {"utilization": part, "resets_at": n}
        for windows, model, until in (({}, "x", None), ({"five_hour": full(50), "seven_day": full(90)}, "x", 90), ({"five_hour": full(50), "seven_day": full(90, 0.8)}, "x", 50), ({"five_hour": full(5)}, "x", None),
                                      ({"seven_day_opus": full(90)}, "claude-opus-5-6", 90), ({"seven_day_opus": full(90)}, "claude-sonnet-5-6", None), ({"five_hour": {"utilization": None, "resets_at": None}}, "x", None),
                                      ({"Gemini, 5 hours": full(50), "Gemini, week": full(90), "Others, week": full(70, 0.1)}, "x", 90), ({"Gemini, week": full(90), "Others, week": full(70)}, "x", None)):
            self.assertEqual(full_until(windows, model, 10), until, windows)

    def test_whose_model_it_is(self):
        links = self.links(anthropic_key="k")
        self.assertEqual(links.split("openai:a:b"), ("openai", "a:b"))
        with self.assertRaisesRegex(ModelError, "Claude Code isn't connected"):
            links.of("claude-opus-5-6")
        self.claude = True
        links = self.links()
        self.assertEqual(links.full("claude-opus-5-6"), "claude:claude-opus-5-6")  # without a connection it means Claude Code
        with self.assertRaisesRegex(ModelError, "ChatGPT isn't connected"):
            links.of("chatgpt:gpt-6.2-sol")

    def test_the_levels_that_a_list_names(self):
        for given, wanted in (({"reasoning": {"supported_efforts": ["max", "high", "low", "minimal"], "mandatory": True}}, ["low", "high", "max"]), ({"reasoning": {"supported_efforts": ["none", "low", "high"]}}, ["none", "low", "high"]),
                              ({"reasoning": {"supported_efforts": None, "mandatory": False}}, ["none", "low", "medium", "high", "xhigh", "max"]), ({"effort": {"supported_levels": ["low", "high"]}}, ["none", "low", "high"]),
                              ({"reasoning": {"mandatory": False}}, None), ({"reasoning": True}, None), ({}, None), ({"effort": {"supported_levels": ["fast"]}}, None)):
            self.assertEqual(llm.levels(given).get("efforts"), wanted, given)

    def test_a_late_list_of_an_earlier_connection(self):
        links = self.links(openai_key="old")

        def slow():
            links.settings.save({"openai_key": "new"})
            links.keep("openai", [{"id": "new", "name": "new"}])
            return [{"id": "old", "name": "old"}]
        links.all["openai"].models = slow
        links.look("openai")
        self.assertEqual([m["id"] for m in links.models()], ["openai:new"])

    def test_the_first_connection_gives_the_model_for_new_chats(self):
        links = self.links(openai_key="k", anthropic_key="k")
        self.assertEqual((links.settings.model, links.full(""), links.link("")), ("", "", None))
        with self.assertRaisesRegex(ModelError, "No model is connected"):
            links.of("")
        links.keep("openai", [{"id": "gpt-6.2-sol", "name": "Sol"}, {"id": "gpt-6-luna", "name": "Luna"}])
        links.keep("anthropic", [{"id": "a", "name": "A"}, {"id": "b", "name": "B", "usual": True}])
        links.settle("anthropic")
        self.assertEqual(links.settings.model, "anthropic:b")  # the service's own choice
        links.settings.save({"model": ""})
        links.settle("openai")
        self.assertEqual(links.settings.model, "openai:gpt-6.2-sol")  # or the first one
        links.settings.save({"model": "openai:gpt-6-luna"})
        links.settle("openai")
        self.assertEqual(links.settings.model, "openai:gpt-6-luna")

    def test_a_newer_one_takes_the_place_of_one_that_is_gone(self):
        links, offers = self.links(openai_key="k", anthropic_key="k"), []
        links.all["openai"].models = lambda: [{"id": m, "name": m.upper()} for m in offers]
        offers[:] = ["gpt-6.3-sol", "gpt-6.2-sol", "gpt-6-luna"]
        links.look("openai")
        mine = {"model": "openai:gpt-6.2-sol", "title_model": "openai:gpt-6-luna", "web_model": "anthropic:gpt-6.2-sol", "agent_models": ["", "openai:gpt-6.2-sol", "openai:gpt-6.3-sol"]}
        links.settings.save(mine)
        links.look("openai")
        self.assertEqual({k: links.chosen()[k] for k in mine}, mine)  # a newer one alone changes nothing
        offers.remove("gpt-6.2-sol")
        links.look("openai")
        self.assertEqual({k: links.chosen()[k] for k in mine}, dict(mine, model="openai:gpt-6.3-sol", agent_models=["", "openai:gpt-6.3-sol"]))
        self.assertEqual(links.settings.replaced, "GPT-6.2-SOL isn't offered any more. GPT-6.3-SOL took its place in Settings.")
        offers[:] = ["gpt-5-luna", "gpt-7-terra"]  # older, or of another kind
        links.look("openai")
        self.assertEqual(links.settings.title_model, "openai:gpt-6-luna")

    def test_newest(self):
        for model, among, found in (("claude-opus-5-6", ["claude-opus-5-8", "claude-sonnet-6-0", "claude-opus-5-5"], "claude-opus-5-8"), ("claude-opus-5-20260101", ["claude-opus-5-1-20261001"], "claude-opus-5-1-20261001"),
                                    ("qwen3.5:9b", ["qwen3.6:9b", "qwen3.7:27b"], "qwen3.6:9b"), ("deepseek/deepseek-v4", ["deepseek/deepseek-v4.1", "deepseek/deepseek-v5-pro"], "deepseek/deepseek-v4.1"),
                                    ("grok-4.3", ["grok-4.20"], None), ("o3", ["o4", "o5-mini"], "o4"), ("gpt-6.2-sol", [], None)):
            self.assertEqual(llm.newest(model, among), found)

    def test_keys_in_what_a_service_says(self):
        key = "sk-very-secret-key"
        links = self.links()
        links.all["openai"] = OpenAI(links.settings, {"id": "openai", "name": "Mine", "kind": "openai", "url": "http://localhost:9", "key": key})
        with mock.patch.object(OpenAI, "models", side_effect=ModelError("permission_error", "%s may not do this" % key)), self.assertLogs("qubane") as log:
            links.look("openai")
        e = ModelError("invalid_request_error", "What is %s?" % key)
        e.link = links.all["openai"]
        for said in (links.problems["openai"], links.explain(e), str(log.output)):
            self.assertNotIn(key, said)
        self.assertIn("may not do this", links.problems["openai"])
        links.all["openai"].service["key"] = "ollama"  # Ollama's own instructions have this as the key, which it doesn't look at
        self.assertEqual(links._clean(links.all["openai"], "Try: ollama pull llama"), "Try: ollama pull llama")

    def test_a_slow_program_does_not_hide_the_other_plans(self):
        links = self.links()
        plan = lambda name, usage: types.SimpleNamespace(id=name, name=name, connected=lambda: True, usage=usage, explain=str)
        links.all = {"claude": plan("claude", lambda: {"windows": {"five_hour": 1}}), "antigravity": plan("antigravity", mock.Mock(side_effect=SandboxError("Docker didn't answer in time.")))}
        self.assertEqual(links.usage(), [{"id": "claude", "name": "claude", "windows": {"five_hour": 1}}, {"id": "antigravity", "name": "antigravity", "windows": {}, "problem": "Docker didn't answer in time."}])


class SigningInWithAProgram(unittest.TestCase):
    """With a stand-in for docker: "run" makes a container after a moment, which stays when docker itself is ended."""

    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder)
        self.there, docker = self.folder + "/container", self.folder + "/docker"
        with open(docker, "w") as f:
            f.write("#!/bin/sh\nsleep 0.3\necho > %s\n[ -e %s/quick ] || exec sleep 20\n" % (self.there, self.folder))
        os.chmod(docker, 0o755)
        patch = mock.patch.dict(os.environ, PATH=self.folder + ":" + os.environ["PATH"])
        patch.start()
        self.addCleanup(patch.stop)
        self.slow, self.removing = 0, threading.Event()
        self.link = Program()
        self.link.settings = types.SimpleNamespace(data=self.folder, dns=(), network="n")
        self.link._prepare(types.SimpleNamespace(_docker=self.docker, _network_up=lambda: None), lambda signed=False: None)
        self.link.name, self.link.opens, self.link.wrong, self.link.image, self.link.ready = "It", re.compile("(https:.+)"), re.compile("(wrong)"), "image", lambda: True
        self.link.folder = self.folder + "/home"

    def docker(self, *args, **options):
        if args[0] == "rm":
            self.removing.set()
            if os.path.exists(self.there):
                os.remove(self.there)
            time.sleep(self.slow)

    def begin(self):
        begun, real = queue.Queue(), self.link._sign_in
        with mock.patch.object(self.link, "_sign_in", lambda now: begun.put(now) or real(now)):
            self.link.sign_in(wait=0)
        now = begun.get(timeout=3)
        self.addCleanup(lambda: now["process"] and now["process"].kill())
        return now

    def over(self, now):
        """The sign-in has ended, and has left nothing behind."""
        self.assertTrue(now["ready"].wait(3))
        time.sleep(0.5)
        self.assertFalse(os.path.exists(self.there))
        self.assertTrue(now["process"] is None or now["process"].poll() is not None)
        self.assertEqual((self.link.shown(), self.link.who), (None, None))

    def test_cancelling_before_docker_is_asked(self):
        self.slow = 0.4
        now = self.begin()
        self.assertTrue(self.removing.wait(3))
        self.link.cancel()
        self.over(now)

    def test_cancelling_while_docker_is_asked(self):
        with mock.patch.object(self.link, "_args", lambda: self.link.cancel() or ()):
            self.over(self.begin())

    def test_cancelling_before_the_container_is_there(self):
        now = self.begin()
        while not now["process"]:
            time.sleep(0.01)
        self.slow = 0.6
        self.link.cancel()
        self.over(now)

    def test_cancelling_after_the_program_is_done(self):
        open(self.folder + "/quick", "w").close()
        asked, go = threading.Event(), threading.Event()
        self.link._status = lambda: (asked.set(), go.wait(5), {"email": "me@example.com"})[2]
        now = self.begin()
        self.assertTrue(asked.wait(3))
        self.link.cancel()
        os.remove(self.there)  # as docker does by itself
        go.set()
        self.over(now)


if __name__ == "__main__":
    unittest.main()
