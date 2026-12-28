"""Antigravity in its own container, on a real Docker, with the real agy and a stand-in for Google's model. Run it like
test_sandbox. The first time, it downloads the program. QUBANE_AGY can name one that is already there."""

import base64
import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
import urllib.parse
import urllib.request

from qubane import antigravity
from qubane.antigravity import Antigravity, Talk, problem, said_so_far
from qubane.engine import Engine
from qubane.links import Links
from qubane.llm import ModelError
from tests.test_sandbox import INSTALLED, OneChat, docker, quiet

HERE = os.path.dirname(os.path.abspath(__file__))
RED = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
KEPT = os.environ.get("QUBANE_AGY")


class Words(unittest.TestCase):
    def test_errors(self):
        for text, kind, said in (("Error 403, Message: Not allowed here., Status: PERMISSION_DENIED, Details: []", "permission_error", "Not allowed here."),
                                 ("Error 429, Message: You exceeded your quota., Status: RESOURCE_EXHAUSTED, Details: []", "rate_limit_error", "You exceeded your quota."),
                                 ("something else broke", "api_error", "something else broke")):
            self.assertEqual((problem(text).kind, str(problem(text))), (kind, said))

    def test_a_late_result(self):
        """agy gives up on a call after three minutes, so it gets an answer before that. The real one comes as a message."""
        import socket
        from qubane import antigravity
        here, there = socket.socketpair()
        self.addCleanup(here.close)
        self.addCleanup(there.close)
        talk = antigravity.Talk("x")
        with mock.patch.object(antigravity, "PATIENCE", 0.1):
            talk._called(here, {"id": 7, "params": {"name": "shell", "arguments": {}}})
            self.assertIn("goes on", there.recv(5000).decode())
        self.assertFalse(talk.finish(talk.events.get()[1], "done", False))

    def test_what_was_said(self):
        picture = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": RED}}
        out = said_so_far([{"role": "user", "content": [{"type": "text", "text": "Look"}, picture]},
                           {"role": "assistant", "content": [{"type": "kept", "by": "x", "block": {}}, {"type": "tool_use", "id": "a", "name": "read", "input": {"path": "x"}}]},
                           {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": [{"type": "text", "text": "it"}, picture]}]}])
        self.assertEqual([b["type"] for b in out], ["text", "image", "text", "image", "text"])
        self.assertIn('You called read: {"path": "x"}', out[2]["text"])


class StandIn:
    """What Qubane needs of agy: it keeps conversations, and answers each message at once."""

    def __init__(self):
        self.talks, self.did, self.error = {}, [], None

    def alive(self):
        return True

    def call(self, method, **params):
        self.did.append((method, params.get("sessionId")))
        return {"sessionId": params.get("sessionId") or "s%d" % len(self.did)} if method in ("session/new", "session/resume") else {}

    def tell(self, method, **params):
        self.did.append((method, params["sessionId"]))

    def ask(self, method, answer, sessionId, prompt):
        self.did.append((method, sessionId, prompt[-1]["text"]))
        if self.error:
            return answer(None, self.error)
        self.talks[sessionId].heard({"sessionUpdate": "agent_message_chunk", "content": {"text": "Hello"}, "messageId": "1"})
        answer({"stopReason": "end_turn"}, None)


class WithoutDocker(unittest.TestCase):
    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        self.link, self.agy = Antigravity(types.SimpleNamespace(data=folder), None), StandIn()
        self.link.running, self.link.limits = lambda: self.agy, lambda model: {}
        timers = threading.enumerate()
        self.addCleanup(lambda: [t.cancel() for t in threading.enumerate() if t not in timers and isinstance(t, threading.Timer)])

    def say(self, *texts):
        """The last text is new. The ones before it are the conversation so far."""
        rows = [{"role": ("user", "assistant")[n % 2], "content": [{"type": "text", "text": t}]} for n, t in enumerate(texts)]
        return "".join(e["delta"]["text"] for e in self.link.stream({"model": "m", "system": "s", "tools": [], "messages": rows, "output_config": {"effort": "high"}}, "chat") if e["type"] == "content_block_delta")

    def test_a_conversation_that_nobody_uses_is_closed(self):
        with mock.patch.object(antigravity, "IDLE", -4.8, create=True):  # it looks for them five seconds later
            self.say("One")
            end = time.time() + 2
            while self.link.talks and time.time() < end:
                time.sleep(0.02)
        self.assertEqual((self.link.talks, self.agy.talks, self.agy.did[-1]), ({}, {}, ("session/close", "s1")))
        self.assertEqual(self.say("One", "Hello", "Two"), "Hello")  # it goes on where it was
        self.assertIn(("session/resume", "s1"), self.agy.did)
        self.assertEqual(self.agy.did[-1], ("session/prompt", "s1", "Two"))

    def test_a_conversation_that_is_used_again_just_now_stays(self):
        self.say("One")
        self.link.talks["chat"].used = 0
        with mock.patch.object(self.link, "_choose", lambda *a: self.link._tidy()):  # it's looked for them while this gets ready
            self.assertEqual(self.say("One", "Hello", "Two"), "Hello")
        self.assertNotIn(("session/close", "s1"), self.agy.did)

    def test_too_long(self):
        """Both ways in which agy says it have the words after which the chat is summarized."""
        said = "The input token count (12) exceeds the maximum number of tokens allowed (10)."
        self.agy.error = {"code": -32603, "message": said}
        with self.assertRaisesRegex(ModelError, "^prompt is too long: The input"):
            self.say("One")
        talk = Talk("x")
        talk.events.put(("text", "\n\u26a0 agent executor error: Error 400, Message: %s, Status: INVALID_ARGUMENT, Details: []" % said, "1"))
        talk.events.put(("end", {}, None))
        with self.assertRaisesRegex(ModelError, "^prompt is too long: The input") as e:
            list(self.link._told(talk, "m"))
        self.assertEqual(e.exception.kind, "invalid_request_error")


@unittest.skipUnless(INSTALLED, "set QUBANE_TESTS=1 to run these")
class Real(OneChat):
    def setUp(self):
        super().setUp()
        self.links = Links(self.box.settings, self.box)
        self.link = self.links.all["antigravity"]
        self.link.folder = tempfile.mkdtemp(dir=os.path.expanduser("~"))  # not the one you're signed in with
        self.link.container, self.link.who, self.link.saved = "qubane-antigravity-test", None, {}
        self.link.file = self.link.folder + "/chats.json"
        if KEPT:
            os.mkdir(self.link.folder + "/bin")
            shutil.copy(KEPT, self.link.folder + "/bin/agy")
            open(self.link.folder + "/bin/looked", "w").close()
        self.engine = Engine(self.box, self.links)
        self.run_ = self.engine.run(self.cid)

    def tearDown(self):
        self.link.close()
        self.box._docker("rm", "-f", self.link.container, self.link.container + "-sign-in", check=False)
        subprocess.run(["rm", "-rf", self.link.folder])
        super().tearDown()

    def until(self, what, seconds=60):
        end = time.time() + seconds
        while not what():
            self.assertLess(time.time(), end, (self.link.signing, self.kinds()))
            time.sleep(0.05)

    def begin(self):
        """agy as if you were signed in, with the stand-in behind it."""
        self.link.more = ("-v", HERE + ":/tests:ro", "-e", "GOOGLE_GEMINI_BASE_URL=http://127.0.0.1:9955", "-e", "GEMINI_API_KEY=x")
        self.link.who = {"email": "me@example.com"}
        self.link._write(".gemini/antigravity-cli/settings.json", '{"modelProvider": "gemini"}')
        self.link.start()
        self.fake()
        self.links.look("antigravity")
        self.engine.edit(self.cid, model="antigravity:gemini-4-neon", effort="high")

    def fake(self):
        docker("exec", "-d", self.link.container, "python", "/tests/fake_gemini.py", "/data/script.json", "/data/seen.jsonl")
        time.sleep(1.5)

    def script(self, *replies):
        with open(self.link.folder + "/script.new", "w") as f:
            json.dump(replies, f)
        os.replace(self.link.folder + "/script.new", self.link.folder + "/script.json")

    def say(self, text, *replies, **more):
        self.script(*replies)
        self.run_.send(text, **more)
        self.until(lambda: self.run_.state == "idle")

    def seen(self):
        with open(self.link.folder + "/seen.jsonl") as f:
            return [m["body"] for m in map(json.loads, f) if "flash" not in m["path"]]

    def kinds(self):
        return [(i["kind"], i["data"].get("text", "")[:120]) for i in self.box.store.items(self.cid)]

    def test_the_real_sign_in(self):
        """As far as it goes without an account: Google's page, and an answer that isn't right, which comes back by itself."""
        url = self.link.sign_in(wait=600)
        self.assertRegex(url or "", r"^https://accounts\.google\.com/\S+redirect_uri=http%3A%2F%2Flocalhost%3A\d+%2F")
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        for _ in range(50):
            with contextlib.suppress(OSError):
                urllib.request.urlopen(q["redirect_uri"] + "?code=wrong&state=" + q["state"]).read()
                break
            time.sleep(0.1)
        self.until(lambda: self.link.shown().get("problem"))
        self.assertRegex(self.link.shown()["problem"], r"^Antigravity didn't sign you in: .")
        self.assertFalse(self.link.connected())

    def test_signing_in_and_out(self):
        self.link.build()
        shutil.copy(HERE + "/fake_agy.sh", self.link.folder + "/bin/agy")
        self.link.on_change = lambda signed=False: None
        self.assertIn("accounts.google.com", self.link.sign_in())
        for _ in range(50):
            with contextlib.suppress(OSError):
                self.assertIn(b"close", urllib.request.urlopen("http://localhost:47114/auth/callback?code=x").read())
                break
            time.sleep(0.1)
        self.until(self.link.connected)
        self.assertEqual(self.link.account(), "me@example.com")
        self.assertTrue(self.link.sign_out())
        self.assertFalse(self.link.connected() or os.path.exists(self.link.folder + "/signed"))

    def test_a_chat(self):
        self.begin()
        self.box.store.update(self.cid, titled=0)
        inside = json.loads(docker("inspect", self.link.container))[0]
        self.assertEqual([m["Destination"] for m in inside["Mounts"] if m["Destination"] != "/tests"], ["/data"])
        self.assertEqual((inside["HostConfig"]["ReadonlyRootfs"], inside["HostConfig"]["CapDrop"]), (True, ["ALL"]))
        models = {m["id"]: m for m in self.links.models()}
        self.assertEqual(models["antigravity:gemini-4-neon"]["efforts"], ["low", "medium", "high", "xhigh"])
        self.say("Make it", [["think", "Look first."], ["text", "I'll make it."], ["tool", "shell", {"command": "echo made > /workspace/x; id -un"}]], [["text", "It is made."]])
        self.assertEqual([k for k, _ in self.kinds()], ["user", "reasoning", "text", "tool", "text"])
        self.assertEqual(self.out("cat /workspace/x"), "made")
        body = self.seen()[0]
        names = {f["name"] for t in body["tools"] for f in t["functionDeclarations"]}
        self.assertLessEqual({n for n in names if not n.startswith("mcp_qubane_")}, {"list_resources", "read_resource", "manage_task"})  # nothing of its own for files and commands
        self.assertIn("mcp_qubane_shell", names)
        self.assertIn("Qubane", body["systemInstruction"]["parts"][0]["text"])
        self.assertEqual(self.engine.chat_info(self.box.chat(self.cid))["tokens"], 1050)
        self.assertEqual(self.engine.chat_info(self.box.chat(self.cid))["cost"], 0)
        self.until(lambda: self.engine.chat_info(self.box.chat(self.cid))["title"] == "A fitting title")
        # a picture from you, another model, and less effort
        self.engine.edit(self.cid, model="antigravity:gemini-4-carbon", effort="max")
        self.say("And this?", [["text", "A dot."]], images=[{"type": "image/png", "data": RED}])
        self.assertIn(RED, json.dumps(self.seen()[-1]["contents"]))
        self.assertIn("It is made.", json.dumps(self.seen()[-1]["contents"]))
        # agy and its container start again
        self.box._docker("restart", "-t", "1", self.link.container)
        self.fake()
        self.say("Still there?", [["text", "Yes."]])
        self.assertEqual(self.kinds()[-1], ("text", "Yes."))
        self.assertIn("It is made.", json.dumps(self.seen()[-1]["contents"]))
        self.assertNotIn("already under way", json.dumps(self.seen()[-1]["contents"]))  # it still had it
        # and Qubane too
        self.link.stop()
        again = Links(self.box.settings, self.box).all["antigravity"]
        self.assertEqual(type(again), type(self.link))
        self.link.talks = {}
        with open(self.link.file) as f:
            self.link.saved = json.load(f)
        self.link.start()
        self.fake()
        self.say("Now?", [["text", "Sure."]])
        self.assertNotIn("already under way", json.dumps(self.seen()[-1]["contents"]))
        self.assertEqual(self.kinds()[-1], ("text", "Sure."))

    def test_stop_and_messages_in_between(self):
        self.begin()
        self.script([["text", "Long "], ["wait", 20], ["text", "text"]])
        self.run_.send("Tell me")
        self.until(lambda: self.kinds()[-1] == ("text", "Long ") or self.kinds()[-1][0] == "text")
        began = time.time()
        self.run_.stop()
        self.until(lambda: self.run_.state == "idle")
        self.assertLess(time.time() - began, 10)
        self.say("Again", [["tool", "shell", {"command": "echo one"}], ["tool", "shell", {"command": "echo two"}]], [["text", "Both."]])
        self.assertEqual([k for k, _ in self.kinds()][-3:], ["tool", "tool", "text"])
        self.assertNotIn("already under way", json.dumps(self.seen()[-1]["contents"]))
        # stopped in the middle of a command
        self.script([["tool", "shell", {"command": "sleep 30"}]], [["text", "No."]])
        self.run_.send("Wait")
        self.until(lambda: self.run_.state == "tool")
        time.sleep(0.5)
        self.run_.stop()
        self.until(lambda: self.run_.state == "idle")
        self.say("Go on", [["text", "Fine."]])
        self.assertEqual(self.kinds()[-1], ("text", "Fine."))
        # a message during a command goes along with its result
        self.script([["tool", "shell", {"command": "sleep 3; echo slept"}]], [["text", "I saw both."]])
        self.run_.send("Sleep")
        self.until(lambda: self.run_.state == "tool")
        self.run_.send("BY THE WAY")
        self.until(lambda: self.run_.state == "idle")
        last = json.dumps(self.seen()[-1]["contents"])
        self.assertLess(last.index("slept"), last.index("BY THE WAY"))
        self.assertEqual(self.kinds()[-1], ("text", "I saw both."))

    def test_answers_stay_with_their_questions(self):
        """What a review found: after a stop, a late end answered the next message, and a second call still ran."""
        self.begin()
        self.script([["text", "Long "], ["wait", 10], ["text", "text"]])
        self.run_.send("One")
        self.until(lambda: self.kinds()[-1][0] == "text")
        self.run_.stop()
        self.until(lambda: self.run_.state == "idle")
        time.sleep(22)
        self.say("Two", [["text", "Answer two."]])
        self.say("Three", [["text", "Answer three."]])
        self.assertEqual([t for k, t in self.kinds() if k == "text"][-2:], ["Answer two.", "Answer three."])
        self.script([["tool", "shell", {"command": "sleep 20"}], ["tool", "shell", {"command": "touch /workspace/deleted"}]], [["text", "I leave it."]])
        self.run_.send("Clean up")
        self.until(lambda: self.run_.state == "tool")
        time.sleep(0.5)
        self.run_.stop()
        self.until(lambda: self.run_.state == "idle")
        self.say("No, don't!", [["text", "I leave it."]])
        self.assertEqual(self.kinds()[-1], ("text", "I leave it."))
        self.assertEqual(self.out("ls /workspace"), "")
        began = time.time()
        self.script([["text", "Quick"], ["wait", 8], ["text", "NEVER"]])  # stopped before agy has begun
        self.run_.send("Hi")
        self.run_.stop()
        self.until(lambda: self.run_.state == "idle")
        self.assertLess(time.time() - began, 7)

    def test_changes_of_the_conversation(self):
        self.begin()
        self.say("My name is Ann", [["text", "Hello Ann."]])
        self.say("And I like red", [["text", "Noted."]])
        n = [i["id"] for i in self.box.store.items(self.cid) if i["kind"] == "user"][1]
        self.run_.rewind(n)
        self.say("And I like blue", [["text", "Blue."]])
        last = json.dumps(self.seen()[-1]["contents"])
        self.assertIn("Hello Ann.", last)
        self.assertNotIn("like red", last)
        self.assertIn("so far. Go on from here.]\\n\\n[Shared", last)
        # tools switched off, and other instructions
        self.engine.edit(self.cid, tools_off=["websearch"])
        self.box.settings.instructions = "Always rhyme."
        self.say("Go", [["text", "Snow."]])
        body = self.seen()[-1]
        self.assertNotIn("mcp_qubane_websearch", json.dumps(body["tools"]))
        self.assertIn("Always rhyme.", json.dumps(body["systemInstruction"]))
        self.assertIn("Blue.", json.dumps(body["contents"]))
        # a summary, and then on with it
        self.script([["text", "SUMMARY: Ann likes blue."]])
        self.run_.summarize()
        self.until(lambda: self.run_.state == "idle")
        self.say("What do I like?", [["text", "Blue!"]])
        last = json.dumps(self.seen()[-1]["contents"])
        self.assertIn("SUMMARY: Ann likes blue.", last)
        self.assertNotIn("Hello Ann.", last)

    def test_persistent_mode_and_subagents(self):
        self.begin()
        self.engine.edit(self.cid, persistent=True)
        self.say("Work", [["text", "I stop early."]], [["tool", "shell", {"command": "echo more"}]], [["tool", "finish", {"message": "All of it is done."}]], [["text", "never"]])
        self.assertIn(("text", "All of it is done."), self.kinds())
        self.assertIn("Persistent mode", json.dumps(self.kinds()))
        self.assertNotIn("never", json.dumps(self.kinds()))
        self.engine.edit(self.cid, persistent=False)
        self.script([["tool", "spawn_agent", {"title": "Say hi", "task": "Say hi", "access": "none"}]], [["text", "One."]], [["text", "Two."]], [["text", "Three."]])
        self.run_.send("Ask a helper")
        self.until(lambda: self.box.store.children(self.cid))
        child = self.box.store.children(self.cid)[0]
        quiet(self.run_)
        self.assertEqual(self.engine.chat_info(self.box.chat(child))["model"], "antigravity:gemini-4-neon")
        self.assertIn("text", [i["kind"] for i in self.box.store.items(child)])
        self.assertEqual(self.kinds()[-1][0], "text")
        self.assertNotIn("error", [k for k, _ in self.kinds()])

    def test_errors(self):
        self.begin()
        self.say("Hi", [["error", 403, "PERMISSION_DENIED", "Not for you."]])
        self.assertEqual(self.kinds()[-1][0], "error")
        self.assertIn("Google doesn't let this account use Antigravity: Not for you.", self.kinds()[-1][1])
        self.script([["text", "Now it works."]])
        self.run_.retry()
        self.until(lambda: self.run_.state == "idle")
        self.assertEqual(self.kinds()[-1], ("text", "Now it works."))
        self.say("More", [["text", "\n\u26a0 This is only text."], ["text", " Really."]])
        self.assertEqual(self.kinds()[-1][0], "text")
        self.assertIn("only text. Really.", self.kinds()[-1][1])
        self.link.agent.process.kill()
        self.say("After a crash", [["text", "Here again."]])
        self.assertEqual(self.kinds()[-1], ("text", "Here again."))
        self.link.who = None
        self.say("Signed out", [["text", "no"]])
        self.assertIn("isn't connected", self.kinds()[-1][1])

    def test_pictures_from_tools(self):
        self.begin()
        with open(self.live + "/a.png", "wb") as f:
            f.write(base64.b64decode(RED))
        self.engine.add_folder(self.cid, self.live, "read")
        name = self.box.store.folders(self.cid)[0]["name"]
        self.say("Look", [["tool", "read", {"path": "/shared/%s/a.png" % name}]], [["text", "Red."]])
        self.assertIn(RED, json.dumps(self.seen()[-1]["contents"]))
        self.assertEqual(self.kinds()[-1], ("text", "Red."))
