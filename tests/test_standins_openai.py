"""Qubane's own client against every stand-in for a service like OpenAI: fake_openai, fake_xai and each one in fake_compatible."""

import base64
import http.client
import json
import re
import socketserver
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

from qubane import llm
from qubane.engine import Engine
from qubane.grok import Grok
from qubane.links import Links
from qubane.llm import ModelError
from qubane.openai import ChatGPT, OpenAI
from qubane.settings import Settings
from tests import directions, test_chat
from tests.fake_compatible import KINDS, FakeCompatible
from tests.fake_openai import DECLINED, FakeOpenAI
from tests.fake_xai import FakeXai

RED = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
LOCAL = ("ollama", "lmstudio", "lmstudio-old", "llamacpp", "vllm", "cloudflare")


class Quick:
    """Servers end at once instead of within half a second, and a service that says how long to wait is believed only a little."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        serve, seconds = socketserver.BaseServer.serve_forever, llm.seconds
        for patch in (mock.patch.object(socketserver.BaseServer, "serve_forever", lambda server, often=0.02: serve(server, 0.02)),
                      *(mock.patch(where + ".seconds", lambda headers: seconds(headers) and seconds(headers) / 50) for where in ("qubane.openai", "qubane.grok"))):
            patch.start()
            cls.addClassCleanup(patch.stop)


class Cases(Quick):
    """What is tried with each service. Whoever uses this has sees and blind: a model that sees pictures, and one that doesn't."""
    sees = blind = ""
    thinks = True  # does it show what the model thinks?

    def go(self, text, model=None, waits=(0, 0, 0), **more):
        self.engine.edit(self.cid, model=model or self.sees)
        with mock.patch.object(OpenAI, "waits", waits):
            self.run_.send(text, **more)
            self.wait()

    def fine(self, *texts):
        self.assertEqual(([e["text"] for e in self.items("error")], [t["text"] for t in self.items("text")]), ([], list(texts)))

    def test_a_plain_answer(self):
        self.go("Hello there")
        self.fine("You said: Hello there")
        self.go("And again")
        self.fine("You said: Hello there", "You said: And again")
        self.assertGreater(self.engine.chat_info(self.box.chat(self.cid))["tokens"], 100)

    def test_thinking(self):
        self.go("!think Let me see. This is a longer thought.\n!text It's four.\\n\\nReally.")
        self.fine("It's four.\n\nReally.")
        self.assertEqual([r["text"].strip() for r in self.items("reasoning")], ["Let me see. This is a longer thought."] * self.thinks)
        self.go("Fine")
        self.fine("It's four.\n\nReally.", "You said: Fine")

    def test_a_call_and_its_result(self):
        self.go('!think I look.\n!text I will look.\n!tool shell {"command": "ls -la \\"/workspace\\""}\n!next\n!think Now I know.\n!text Two files.')
        self.fine("I will look.", "Two files.")
        self.assertEqual(self.box.did, ['ls -la "/workspace"'])
        self.go("Thanks")
        self.fine("I will look.", "Two files.", "You said: Thanks")

    def test_two_calls_at_once(self):
        self.go('!tool shell {"command": "ls"}\n!tool shell {"command": "date"}\n!next\n!tool shell {"command": "pwd"}\n!next\n!text All done.')
        self.fine("All done.")
        self.assertEqual(sorted(self.box.did[:2]) + self.box.did[2:], ["date", "ls", "pwd"])

    def test_a_picture(self):
        self.go("Look", images=[{"type": "image/png", "data": RED}])
        self.fine("You said: Look")

    def test_a_picture_from_a_tool(self):
        self.box.read_file = lambda cid, path: base64.b64decode(RED)
        self.go('!tool read {"path": "/workspace/a.png"}\n!next\n!text Red.')
        self.fine("Red.")

    def test_a_model_that_cannot_see(self):
        self.go("Look", self.blind, waits=(), images=[{"type": "image/png", "data": RED}])  # at once, without waiting for it to pass
        self.fine("You said: Look")

    def test_an_error(self):
        self.go("!error 400 invalid_request_error Something odd")
        self.assertIn("Something odd", self.items("error")[-1]["text"])
        self.assertNotIn("{", self.items("error")[-1]["text"])
        self.go("Go on")
        self.assertEqual(self.items("text")[-1]["text"], "You said: Go on")

    def test_trying_again(self):
        self.go("!error 500 api_error Oops times=2\n!text There.")
        self.fine("There.")

    def test_too_many_requests(self):
        self.go("!error 429 rate_limit_error Slow down after=1 times=1\n!text There.")
        self.fine("There.")

    def test_a_cut(self):
        self.go("!text Half a\n!cut")
        self.assertEqual(self.items("text")[0]["text"], "Half a")
        self.assertRegex(self.items("error")[-1]["text"], "middle of a reply|connection broke")
        self.go("Go on")
        self.assertEqual(self.items("text")[-1]["text"], "You said: Go on")

    def test_an_error_in_the_middle(self):
        self.go("!text Half a\n!break The model crashed")
        self.assertIn("The model crashed", self.items("error")[-1]["text"])

    def test_the_limit_of_a_reply(self):
        self.go("!text First\n!limit\n!next\n!text Second")
        self.fine("First", "Second")

    def test_a_model_that_declines(self):
        self.go("!redacted\n!text Well.\n!refuse")
        self.assertEqual(self.items("error"), [])
        said = " ".join(t["text"] for t in self.items("text"))
        self.assertTrue(said.startswith("Well.") and (DECLINED in said or "blocked this message" in self.items("notice")[-1]["text"]), (said, self.items("notice")))
        self.go("Go on")
        self.assertEqual(self.items("text")[-1]["text"], "You said: Go on")

    def small(self):
        """From now on it takes in only a little more than the tools and the last messages."""
        raise NotImplementedError

    def test_a_chat_that_is_too_long(self):
        """The service says no, and Qubane makes a summary and goes on."""
        for n in range(3):
            self.go("Message %d " % n + "word " * 4000)
        self.small()
        self.go("The last one")
        self.assertEqual(self.items("error"), [])
        self.assertIn("summary", [k for k, _ in self.kinds()])

    def test_a_chat_that_began_with_claude(self):
        """Its calls have other ids, and there are no thoughts that this service can have back."""
        self.say("Look", [("think", "Hm"), ("tool", "shell", {"command": "ls"})], [("text", "Two files.")])
        self.go('!tool shell {"command": "date"}\n!next\n!text Tuesday.')
        self.fine("Two files.", "Tuesday.")

    def test_writing_while_a_tool_runs(self):
        """The message goes along with the result."""
        self.engine.edit(self.cid, model=self.sees)
        self.run_.send('!tool shell {"command": "nap 0.2"}\n!next\n!text Done with it.')
        self.until(lambda: self.box.did)
        self.run_.send("!text I saw that.")
        self.wait()
        self.assertEqual(self.items("error"), [])
        self.assertIn("I saw that.", [t["text"] for t in self.items("text")])


class Compatible(Cases):
    name = ""

    def setUp(self):
        directions.times.clear()
        super().setUp()
        self.c = FakeCompatible()
        self.addCleanup(self.c.close)
        self.sid = self.engine.links.set_service("openai", self.name, self.c.at(self.name), "" if self.name in LOCAL else "key")
        self.link = self.engine.links.all[self.sid]
        self.engine.links.look(self.sid)
        have = KINDS[self.name].models
        self.sees, self.blind = (next((self.sid + ":" + m for m, can in have.items() if bool(can.get("sees")) == sees), "") for sees in (True, False))
        self.sees = self.sees or self.blind

    def small(self):
        self.c.room = 11000

    def test_the_list_of_models(self):
        models = self.link.check()
        self.assertEqual([m["id"] for m in models], list(KINDS[self.name].models))
        self.assertTrue(all(m["name"] for m in models))
        if self.name in ("llamacpp", "vllm", "openrouter", "groq", "mistral", "together"):  # those that say how much a model holds
            self.assertEqual([m["context"] for m in models], [can["room"] for can in KINDS[self.name].models.values()])

    def test_a_wrong_key(self):
        if self.name in LOCAL:
            self.skipTest("it takes everybody")
        self.link.service["key"] = "wrong"
        with self.assertRaises(ModelError) as e:
            self.link.check()
        self.assertEqual(e.exception.kind, "authentication_error")


class Ollama(Compatible, test_chat.Base):
    name = "ollama"
    def test_the_limit_of_a_reply(self):
        """It says that such a reply is complete, so Qubane can't know better."""
        self.go("!text First\n!limit\n!next\n!text Second")
        self.fine("First")

    def test_another_model_after_one_without_tools(self):
        """The error is about the tools, although Chat Completions first finds that it can't think, and the other models stay with Responses."""
        self.go("Hello", self.sid + ":llama3.2:3b")
        with mock.patch.object(self.link, "sure", False), mock.patch.object(self.link, "old", None):  # as after a start of Qubane
            self.go("Hello", self.sid + ":gemma3:4b")
            self.assertIn("can't use tools", self.items("error")[-1]["text"])
            self.go("Hello again", self.sid + ":llama3.2:3b")
            self.assertTrue(self.c.requests[-1]["path"].endswith("/responses"))
        self.assertEqual([t["text"] for t in self.items("text")], ["You said: Hello", "You said: Hello again"])


class LMStudio(Compatible, test_chat.Base):
    name = "lmstudio"


class OldLMStudio(Compatible, test_chat.Base):
    name = "lmstudio-old"


class LlamaCpp(Compatible, test_chat.Base):
    name = "llamacpp"


class VLLM(Compatible, test_chat.Base):
    name = "vllm"

    def test_an_error_in_the_middle(self):
        """It doesn't get to say what it was."""
        self.go("!text Half a\n!break The model crashed")
        self.assertRegex(self.items("error")[-1]["text"], "middle of a reply|connection broke")


class LiteLLM(Compatible, test_chat.Base):
    name = "litellm"

    def test_going_on_with_openai(self):
        """OpenAI takes no call_id of more than 64 letters. LiteLLM has 420, with something in them that it needs back."""
        ai = FakeOpenAI()
        self.addCleanup(ai.close)
        other = self.engine.links.set_service("openai", "OpenAI", ai.url + "/v1", "key")
        self.go('!tool shell {"command": "ls"}\n!next\n!text Two files.')
        for home, refused in (("x", 1), (ai.url + "/v1", 0)):  # another service says it first. OpenAI's own gets them short from the start
            ai.refuse.clear()
            with self.subTest(home), mock.patch.object(OpenAI, "home", home), mock.patch.object(self.engine.links.all[other], "learned", {}):
                self.go("And now?", other + ":gpt-6.2-sol")
                self.go("And then?", other + ":gpt-6.2-sol")
                self.assertEqual((self.items("error"), len(ai.refuse)), ([], refused))
        self.assertEqual({len(i["call_id"]) for r in ai.requests for i in r["body"]["input"] if "call_id" in i}, {29})
        self.go("Thanks")
        self.assertIn("__thought__", json.dumps(self.c.requests[-1]["body"]))


class OpenRouter(Compatible, test_chat.Base):
    name = "openrouter"

    def test_one_that_always_thinks(self):
        model = next(m for m in self.engine.links.models() if m["id"].endswith(self.sees))
        self.assertEqual(model["efforts"], ["low", "medium", "high", "xhigh", "max"])
        self.engine.edit(self.cid, effort="none")
        self.go("Hello")
        self.assertEqual([i["text"] for i in self.items("notice")], ["%s can't work without thinking, so it works with Low." % model["name"]])


class Groq(Compatible, test_chat.Base):
    name = "groq"


class Mistral(Compatible, test_chat.Base):
    name = "mistral"

    def test_what_it_wants_differently_is_learned_once(self):
        """And what is sent stays the same from then on, so that it comes from the cache."""
        self.test_a_chat_that_began_with_claude()
        self.go("!text I saw it.", images=[{"type": "image/png", "data": RED}])
        self.go('!tool shell {"command": "pwd"}\n!next\n!text Here.')
        self.assertEqual(self.items("error"), [])
        self.assertEqual(sum(n == "mistral" and "Tool call id" in json.dumps(said) for n, _, said in self.c.no), 1)
        sent = [r["body"]["messages"] for r in self.c.requests if r["path"].endswith("/chat/completions") and r["body"].get("tools")]
        self.assertEqual(sent[-1][:len(sent[-2])], sent[-2])
        self.assertNotIn("toolu_", json.dumps(sent[-1]))


class DeepSeek(Compatible, test_chat.Base):
    name = "deepseek"

    def test_without_thinking(self):
        """Its list names the levels. Back with thinking, the earlier replies without any are no problem."""
        model = next(m for m in self.engine.links.models() if m["id"].endswith(self.sees))
        self.assertEqual(model["efforts"], ["none", "low", "high", "max"])
        self.go("!think Hm.\n!text One.")
        self.assertEqual(len(self.items("reasoning")), 1)
        self.engine.edit(self.cid, effort="none")
        self.go('!think Hm.\n!tool shell {"command": "pwd"}\n!next\n!text Two.')
        sent = self.c.requests[-1]["body"]
        self.assertEqual((len(self.items("reasoning")), sent.get("reasoning_effort") or sent["reasoning"]), (1, "none" if self.name == "deepseek-chat" else {"effort": "none"}))
        self.engine.edit(self.cid, effort="high")
        self.go("!think Hm.\n!text Three.")
        self.assertEqual((len(self.items("reasoning")), self.items("error"), self.items("notice")), (2, [], []))


class DeepSeekChat(DeepSeek):
    name = "deepseek-chat"


class Together(Compatible, test_chat.Base):
    name = "together"


class Gemini(Compatible, test_chat.Base):
    name, thinks = "gemini", False


class Cloudflare(Compatible, test_chat.Base):
    name = "cloudflare"


class Pictures(unittest.TestCase):
    def test_words_about_them(self):
        """Whether a model can't see at all, or something is wrong with one picture. Then it's not without all of them that it's asked again."""
        for text in ("image input is not supported - hint: if this is unexpected, you may need to provide the mmproj", "At most 0 image(s) may be provided in one prompt.", "Invalid content type. image_url is only supported by certain models.",
                     "Failed to deserialize the JSON body into the target type: messages[1]: unknown variant `image_url`, expected `text` at line 1 column 5218", "messages[1].content must be a string", "'messages.1.content' : value must be a string",
                     "Image input is not enabled for this model", "Model does not support images. Please use a model that does.", "No endpoints found that support image input", "Vision is not supported", "Unsupported modality: image"):
            self.assertTrue(llm.sightless(text), text)
        for text in ("At most 5 image(s) may be provided in one prompt. Set `--limit-mm-per-prompt` to increase this limit.", "this model only supports one image while more than one image requested", "Only 3 images are supported", "Unsupported image media type: image/bmp",
                     "The image data you provided does not represent a valid image. Please check your input and try again with one of the following image formats: ['image/jpeg', 'image/png']", "At least one of the image dimensions exceed max allowed size: 8000 pixels",
                     "image/svg+xml is not supported", "Image size 9000x9000 is not supported", "Image URLs are not supported, use base64", "The image type is not supported", "llama does not support tools", "The model is overloaded"):
            self.assertFalse(llm.sightless(text), text)


class Unchanged(unittest.TestCase):
    """What OpenAI, ChatGPT and Grok get for an ordinary chat, letter by letter. Any difference makes them read the whole chat anew, for money."""

    def test_requests(self):
        text, picture = lambda t, **more: dict({"type": "text", "text": t}, **more), {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": RED}}
        kept = {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Hm"}], "encrypted_content": "secret"}
        body = {"model": "m-1", "system": "Be kind.", "by": "me", "max_tokens": 1000, "output_config": {"effort": "high"}, "tools": [{"name": "shell", "description": "Runs", "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}], "messages": [
            {"role": "user", "content": [text("Look é"), picture]},
            {"role": "assistant", "content": [{"type": "kept", "by": "me", "block": kept}, text("I look.", phase="commentary"), {"type": "tool_use", "id": "toolu_01AbC-d", "name": "shell", "input": {"command": "ls ü"}}, {"type": "tool_use", "id": "call_1", "name": "shell", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_01AbC-d", "content": [text("a picture"), picture]}, {"type": "tool_result", "tool_use_id": "call_1", "content": "ok"}, text("And?")]},
            {"role": "assistant", "content": [text("Two files.")]}, {"role": "user", "content": [text("Thanks")]}]}
        said, seen = lambda t: {"type": "input_text", "text": t}, {"type": "input_image", "image_url": "data:image/png;base64," + RED}
        before = [{"type": "message", "role": "user", "content": [said("Look é"), seen]}, kept, {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "I look."}], "phase": "commentary"},
                  {"type": "function_call", "call_id": "toolu_01AbC-d", "name": "shell", "arguments": '{"command": "ls ü"}'}, {"type": "function_call", "call_id": "call_1", "name": "shell", "arguments": "{}"}]
        results = lambda first: [{"type": "function_call_output", "call_id": "toolu_01AbC-d", "output": first}, {"type": "function_call_output", "call_id": "call_1", "output": "ok"}]
        after = [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Two files."}]}, {"type": "message", "role": "user", "content": [said("Thanks")]}]
        whole = before + results([said("a picture"), seen]) + [{"type": "message", "role": "user", "content": [said("And?")]}] + after
        beside = before + results("a picture\n[The picture follows.]") + [{"type": "message", "role": "user", "content": [said("[From the tool call above:]"), seen, said("And?")]}] + after
        settings = Settings(tempfile.mkdtemp(), openai_url=OpenAI.home, openai_key="key")
        for link, items in ((OpenAI(settings), whole), (ChatGPT(settings), whole), (Grok(settings), beside)):
            sent = {"model": "m-1", "instructions": "Be kind.", "input": items, "store": False, "stream": True, "tools": [{"type": "function", "name": "shell", "description": "Runs", "parameters": body["tools"][0]["input_schema"], "strict": False}],
                    "reasoning": {"effort": "high", "summary": "auto"}, "include": ["reasoning.encrypted_content"], "prompt_cache_key": "qubane-1"}
            asked = []
            with self.subTest(link.name), mock.patch.object(link, "_open", lambda method, path, body=None, **more: asked.append((method, path, json.dumps(body))) or (mock.Mock(), mock.Mock(status=400, headers={}, read=lambda *most: b'{"error": "no"}'))):
                self.assertRaises(ModelError, list, link.stream(body, "qubane-1"))
                self.assertEqual(asked, [("POST", "/responses", json.dumps(sent))])


class ManyAtOnce(Quick, unittest.TestCase):
    """The first message of a chat and its title are asked for at the same time, before it's known whether a service has Responses.
    So each request has to judge by what it got itself."""
    BODY = {"system": "s", "messages": [{"role": "user", "content": [{"type": "text", "text": "Hi"}]}], "output_config": {"effort": "high"}}

    def link(self, name):
        self.c = FakeCompatible()
        self.addCleanup(self.c.close)
        link = OpenAI(Settings(tempfile.mkdtemp()), {"id": "x", "name": name, "kind": "openai", "url": self.c.at(name), "key": ""})
        self.body, link.waits = dict(self.BODY, model=link.models()[0]["id"]), (0, 0)
        return link

    def ask(self, link):
        try:
            return "".join(e["delta"].get("text", "") for e in link.stream(self.body, "") if e["type"] == "content_block_delta")
        except ModelError as e:
            return str(e)

    def at_once(self, link, many):
        said = []
        threads = [threading.Thread(target=lambda: said.append(self.ask(link))) for _ in range(many)]
        [t.start() for t in threads]
        [t.join(20) for t in threads]
        return said

    def test_one_after_the_other(self):
        """Both were refused. One of them only goes on when the other one has its answer."""
        for name in ("cloudflare", "lmstudio-old"):
            link = self.link(name)
            both, done, late = threading.Barrier(2), threading.Event(), []

            def held(real):
                def wait(*args):
                    if threading.current_thread() not in late and not both.broken and both.wait(5):
                        late.append(threading.current_thread())
                        done.wait(5)
                        both.abort()
                    return real(*args)
                return wait
            link._found = lambda body, real=link._found: (real(body), done.set())
            with self.subTest(name), mock.patch.object(link, "_error", held(link._error)), mock.patch.object(link, "told", held(link.told)):
                self.assertEqual(self.at_once(link, 2), ["It costs 42 euros."] * 2)
                self.assertEqual((link.old, link.sure, len(late)), (True, True, 1))

    def test_many(self):
        for name, old in (("cloudflare", True), ("lmstudio-old", True), ("vllm", False)):
            for _ in range(3):
                link = self.link(name)
                with self.subTest(name):
                    self.assertEqual(self.at_once(link, 12), ["It costs 42 euros."] * 12)
                    self.assertEqual((link.old, link.sure), (old, True))
                    self.assertEqual(self.ask(link), "It costs 42 euros.")
                    self.assertTrue(self.c.requests[-1]["path"].endswith("/chat/completions" if old else "/responses"))

    def test_one_that_fails_for_a_moment(self):
        """It has Responses. Whoever gets an error is answered in the other way, and a reply through Responses counts for more."""
        for wrong in (1, 6, 12):
            link, failed, lock = self.link("vllm"), [], threading.Lock()

            def moment(method, path, body=None, *args, real=link._open, **more):
                with lock:
                    bad = path == "/responses" and len(failed) < wrong and not failed.append(1)
                return (mock.Mock(), mock.Mock(status=500, headers={}, read=lambda *most: b'{"error": {"message": "It broke"}}')) if bad else real(method, path, body, *args, **more)
            with self.subTest(wrong), mock.patch.object(link, "_open", moment):
                self.assertEqual(self.at_once(link, 12), ["It costs 42 euros."] * 12)
                self.assertEqual(self.ask(link), "It costs 42 euros.")
                failed.extend([1] * wrong)  # now it works again
                if link.old:  # all of them went the other way, so it's looked at again later
                    with mock.patch("qubane.openai.time.monotonic", lambda real=time.monotonic: real() + 700):
                        self.assertEqual(self.ask(link), "It costs 42 euros.")
                self.assertEqual((link.old, link.sure, link.until), (False, True, None))

    def test_one_that_is_known(self):
        """Later errors don't change what it has, however many there are."""
        link = self.link("vllm")
        self.ask(link)
        broken = lambda method, path, *args, **more: (mock.Mock(), mock.Mock(status=403, headers={}, read=lambda *most: b"<html>"))
        with mock.patch.object(link, "_open", broken):
            self.assertEqual({"403" in s for s in self.at_once(link, 12)}, {True})
        self.assertEqual((self.ask(link), link.old), ("It costs 42 euros.", False))


# ---------------------------------------------------------------- OpenAI and xAI

class WithOpenAI(Cases, test_chat.Base):
    sees = "openai:gpt-6.2-sol"
    test_a_model_that_cannot_see = None  # all of them do

    def start_engine(self):
        directions.times.clear()
        self.ai = FakeOpenAI()
        self.addCleanup(self.ai.close)
        self.addCleanup(setattr, OpenAI, "home", OpenAI.home)
        OpenAI.home = self.ai.url + "/v1"
        self.settings = Settings(self.data, openai_url=OpenAI.home, openai_key="key")
        self.box = self.box_class(self.settings)
        self.engine = Engine(self.box, Links(self.settings, claude=test_chat.Beside(self.settings, self.claude.url)))
        self.engine.links.look("openai")

    def small(self):
        self.ai.most = 30000

    def tearDown(self):
        self.assertEqual(self.ai.refuse, [])

    def test_what_policies_stop(self):
        self.go("!refuse cyber")
        self.assertEqual(self.items("notice")[-1]["text"], "OpenAI API blocked this message. This request was flagged for cyber policy. The model won't see it again.")
        self.go("!refuse filter")
        self.assertEqual((self.items("notice")[-1]["text"], self.items("error")), ("OpenAI API blocked this message. The model won't see it again.", []))
        self.go("Hello")
        self.assertNotIn("refuse", json.dumps(self.ai.requests[-1]["body"]["input"]))

    def test_parts_of_a_summary(self):
        self.go("!think First|Second\n!text Yes")
        self.assertEqual(self.items("reasoning")[0]["text"], "First\n\nSecond")

    def test_overloaded_in_the_middle(self):
        self.go("!break Overloaded")
        self.assertIn("overloaded right now", self.items("error")[-1]["text"])

    def test_what_it_refuses(self):
        """That the stand-in is as strict as it says."""
        call = lambda i: {"type": "function_call", "call_id": i, "name": "f", "arguments": "{}"}
        out = lambda i: {"type": "function_call_output", "call_id": i, "output": "x"}
        user = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Hi"}]}
        tool = lambda **rules: {"type": "function", "name": "f", "description": "", "parameters": dict({"type": "object"}, **rules), "strict": False}
        for more, code in (({"input": [user, call("c" * 65), out("c" * 65)]}, "string_above_max_length"), ({"input": [user, call("a")]}, None), ({"input": [user, out("a")]}, None), ({"foo": 1}, "unknown_parameter"),
                           ({"tools": [tool(properties={"a": {"type": "array"}})]}, "invalid_function_parameters"), ({"tools": [tool(type="string")]}, "invalid_function_parameters"), ({"temperature": 1}, "unsupported_parameter"),
                           ({"input": [user, {"type": "reasoning", "summary": [], "encrypted_content": "other"}, call("a"), out("a")]}, "invalid_encrypted_content"), ({"input": [{"type": "message", "role": "system", "content": user["content"]}]}, "invalid_value")):
            status, said = post(self.ai.url + "/v1/responses", dict({"model": "m", "input": [user], "store": False, "stream": True}, **more), authorization="Bearer key")
            self.assertEqual((status, json.loads(said)["error"]["code"]), (400, code), more)
        self.ai.refuse.clear()


def post(url, body, **headers):
    where = urllib.parse.urlsplit(url)
    c = http.client.HTTPConnection(where.netloc, timeout=10)
    c.request("POST", where.path, json.dumps(body), headers)
    r = c.getresponse()
    out = r.status, r.read().decode()
    c.close()
    return out


def visit(url, **fields):
    """What a browser does with an address, or with a form when there are fields: (status, text, where it leads)."""
    where = urllib.parse.urlsplit(url)
    c = http.client.HTTPConnection(where.netloc, timeout=10)
    c.request("POST" if fields else "GET", where.path + ("?" + where.query if where.query else ""), urllib.parse.urlencode(fields) if fields else None, {"accept": "text/html"})
    r = c.getresponse()
    out = r.status, r.read().decode(), r.getheader("location")
    c.close()
    return out


class SigningInToChatGPT(Quick, unittest.TestCase):
    BACK = "http://127.0.0.1:1184/auth/callback"

    def setUp(self):
        self.ai = FakeOpenAI(page=True)
        self.addCleanup(self.ai.close)
        self.link = ChatGPT(Settings(tempfile.mkdtemp()))
        self.link.issuer, self.link.resource, self.link.waits = self.ai.url, self.ai.url + "/v1", ()

    def choose(self, choice, account=None, other=False):
        """Go by the page, as a browser does. Returns the query of the address that it leads back to."""
        status, text, _ = visit(self.link.sign_in(self.BACK, other))
        self.assertEqual(status, 200, text)
        fields = {k: v.replace("&amp;", "&").replace("&#x27;", "'") for k, v in re.findall(r"<input type=hidden name='([^']*)' value='([^']*)'", text)}
        self.assertEqual(re.findall(r"<button name=choice value=(\w+)>([^<]+)", text), [("allow", "Allow"), ("without", "Allow, but without the plan"), ("deny", "Don't allow")])
        status, _, to = visit(self.ai.url + "/api/accounts/authorize/decide?" + urllib.parse.urlencode(dict(fields, choice=choice, account=account or re.search(r"<option(?: selected)?>([^<]+)", text)[1])))
        self.assertEqual((status, to.split("?")[0]), (302, self.BACK))
        return to.split("?")[1]

    def ask(self, text="Hi", model="gpt-6.2-sol"):
        return self.link.ask(model, "s", text)[0]

    def test_the_three_answers(self):
        with self.assertRaisesRegex(ValueError, "didn't sign you in"):
            self.link.signed_in(self.choose("deny"))
        with self.assertRaisesRegex(ValueError, "may not use your ChatGPT plan"):
            self.link.signed_in(self.choose("without"))
        self.assertFalse(self.link.connected())
        self.link.signed_in(self.choose("allow"))
        self.assertEqual((self.link.account(), self.ask()), ("me@example.com", "It costs 42 euros."))

    def test_another_account(self):
        self.link.signed_in(self.choose("allow"))
        with self.assertRaisesRegex(ValueError, "another account"):
            self.link.signed_in(self.choose("allow", "other@example.com"))
        self.link.signed_in(self.choose("allow", "other@example.com", other=True))
        self.assertEqual(self.link.account(), "other@example.com")

    def test_a_code_works_once_and_only_for_its_sign_in(self):
        query = self.choose("allow")
        proof = self.link.waiting["proof"]
        self.link.waiting["proof"] = "wrong" * 10
        with self.assertRaisesRegex(ValueError, "verifier is wrong"):
            self.link.signed_in(query)
        query = self.choose("allow")
        waiting = dict(self.link.waiting)
        self.link.signed_in(query)
        self.link.waiting = waiting
        with self.assertRaisesRegex(ValueError, "was used"):
            self.link.signed_in(query)
        self.assertNotEqual(proof, waiting["proof"])

    def test_access_that_ends(self):
        self.ai.life = 1
        self.link.signed_in(self.choose("allow"))
        self.ask()
        self.ask()
        self.assertGreater(self.ai.count, 1)  # so short a life is renewed each time
        old = self.link.have["access_token"]
        self.ai.until[old] = 0
        self.link._save(until=time.time() + 3600)  # it ends sooner than it was said
        self.ask()
        self.assertNotEqual(self.link.have["access_token"], old)

    def test_a_sign_in_that_was_ended(self):
        self.link.signed_in(self.choose("allow"))
        visit(self.ai.url + "/stand-in?revoked=1")
        with self.assertRaises(ModelError) as e:
            self.ask()
        self.assertEqual((e.exception.kind, self.link.connected()), ("authentication_error", False))
        self.link.signed_in(self.choose("allow"))
        self.ask()

    def test_plans(self):
        self.link.signed_in(self.choose("allow"))
        for plan, kind, said in (("used-up", "rate_limit_error", "limit of your ChatGPT plan"), ("not-covered", "permission_error", "can't use its plan"), ("unavailable", "overloaded_error", "could not be checked")):
            self.assertEqual(json.loads(visit(self.ai.url + "/stand-in?plan=" + plan)[1])["plan"], plan)
            with self.assertRaisesRegex(ModelError, said) as e:
                self.ask()
            self.assertEqual(e.exception.kind, kind)
        self.ai.plan = "covered"
        self.ask()


class WithGrok(Cases, test_chat.Base):
    sees, blind = "grok:grok-4.7", "grok:grok-4.20-0309-reasoning"

    def setUp(self):
        directions.times.clear()
        self.xai = FakeXai(page=True)
        self.addCleanup(self.xai.close)
        patch = mock.patch.multiple(Grok, issuer=self.xai.url, resource=self.xai.url + "/v1")
        patch.start()
        self.addCleanup(patch.stop)
        super().setUp()
        self.link = self.engine.links.all["grok"]
        self.sign_in("approve")
        self.engine.links.look("grok")

    def small(self):
        self.xai.most = 30000

    def sign_in(self, choice):
        """Go by the page, as you do in a browser."""
        url = self.link.sign_in()
        code = self.link.signing["code"]
        self.assertIn("isn't valid", visit(self.xai.url + "/device?user_code=XXXX-0000")[1])
        text = visit(url)[1]
        self.assertTrue(code in text and "Approve" in text and "Deny" in text)
        if choice:
            visit(self.xai.url + "/device", user_code=code, choice=choice)
        self.over()

    def over(self):
        end = time.time() + 15
        while (self.link.signing or {}).get("step") == "waiting" and time.time() < end:
            time.sleep(0.02)
        self.assertLess(time.time(), end)

    def test_a_model_that_declines(self):
        """It doesn't get to: xAI itself says no."""
        self.go("!text Well.\n!refuse")
        self.assertRegex(self.items("notice")[-1]["text"], "blocked this message. Content violates usage guidelines")



if __name__ == "__main__":
    unittest.main()
