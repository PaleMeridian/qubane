"""Claude Code in its own container, on a real Docker. Run it like test_sandbox. The first time, it downloads the image."""

import contextlib
import glob
import json
import os
import subprocess
import tempfile
import time
import unittest
import urllib.request

from qubane.engine import Engine
from qubane.links import Links
from qubane.llm import ModelError
from tests.test_sandbox import INSTALLED, OneChat, docker

HERE = os.path.dirname(os.path.abspath(__file__))


@unittest.skipUnless(INSTALLED, "set QUBANE_TESTS=1 to run these")
class Real(OneChat):
    def setUp(self):
        super().setUp()
        self.links = Links(self.box.settings, self.box)
        self.link = self.links.all["claude"]
        self.link.folder = tempfile.mkdtemp(dir=os.path.expanduser("~"))  # not the one you're signed in with
        self.link.container, self.link.who = "qubane-claude-test", None

    def tearDown(self):
        self.link.cancel()
        self.box._docker("rm", "-f", self.link.container, self.link.container + "-sign-in", check=False)
        subprocess.run(["rm", "-rf", self.link.folder])
        super().tearDown()

    def until(self, what, seconds=30):
        end = time.time() + seconds
        while not what():
            self.assertLess(time.time(), end, self.link.signing)
            time.sleep(0.05)

    def stand_in(self):
        self.link.more = ("-v", HERE + "/fake_sign_in.sh:/usr/local/bin/claude:ro")

    def test_the_real_sign_in(self):
        """As far as it goes without an account: the page to open, and a code that isn't right."""
        url = self.link.sign_in(wait=40)
        self.assertRegex(url or "", r"^https://claude\.(com|ai)/\S+redirect_uri=http%3A%2F%2Flocalhost%3A\d+%2Fcallback")
        self.assertEqual(self.link.shown(), {"step": "waiting", "url": url})
        self.link.code("wrong#code")
        self.until(lambda: self.link.shown().get("problem"))
        self.assertRegex(self.link.shown()["problem"], r"^Claude Code didn't sign you in: .")
        self.link.sign_in(wait=40)
        self.link.cancel()
        self.assertIsNone(self.link.shown())
        self.assertFalse(self.link.connected())
        self.until(lambda: not docker("ps", "-q", "--filter", "name=qubane-claude-test-sign-in"))

    def test_signing_in_and_out(self):
        self.stand_in()
        self.link.on_change = lambda signed=False: None
        self.assertIn("claude.example", self.link.sign_in())
        for _ in range(50):  # it opens the page a moment before it listens
            with contextlib.suppress(OSError):
                self.assertIn(b"close", urllib.request.urlopen("http://localhost:47113/callback?code=x").read())
                break
            time.sleep(0.1)
        self.until(self.link.connected)
        self.assertEqual(self.link.account(), "me@example.com, Max")
        self.assertEqual(oct(os.stat(self.link.folder).st_mode & 0o777), "0o700")
        self.assertTrue(self.link.sign_out())
        self.assertFalse(self.link.connected() or os.path.exists(self.link.folder + "/claude/.credentials.json"))

    def test_a_chat(self):
        """The real Claude Code, with a stand-in for Anthropic behind it."""
        script = [[["think", "Look first."], ["tool", "shell", {"command": "echo made > /workspace/x; id -un"}]], [["text", "It is made."]], [["text", "Second answer."]]]
        with open(self.link.folder + "/script.json", "w") as f:
            json.dump(script, f)
        self.link.more = ("-v", HERE + ":/tests:ro", "-e", "QUBANE_EXTRA=" + json.dumps({"ANTHROPIC_BASE_URL": "http://127.0.0.1:9911", "ANTHROPIC_API_KEY": "x", "CLAUDE_CODE_MAX_RETRIES": "0", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}))
        self.link.who = {"email": "me@example.com", "plan": "max"}
        self.link.start()
        c = self.link.container
        docker("exec", "-d", c, "python", "/tests/fake_claude.py", "/data/script.json", "/data/seen.jsonl")
        time.sleep(1.5)
        # nothing of yours is in there
        inside = json.loads(docker("inspect", c))[0]
        self.assertEqual([m["Destination"] for m in inside["Mounts"] if m["Destination"] != "/tests"], ["/data"])
        self.assertEqual((inside["HostConfig"]["ReadonlyRootfs"], inside["HostConfig"]["CapDrop"], inside["HostConfig"]["PortBindings"] or {}), (True, ["ALL"], {}))
        self.links.settings.model = ""
        self.links.look("claude")
        offers = {m["id"]: m for m in self.links.models() if m["link"] == "claude"}
        self.assertLessEqual({"claude:claude-opus-5-6", "claude:claude-opus-5-5"}, set(offers))
        self.assertIn("high", offers["claude:claude-opus-5-6"]["efforts"])
        engine = Engine(self.box, self.links)
        self.assertEqual(self.links.split(self.links.settings.model)[0], "claude")
        engine.edit(self.cid, model="claude-opus-5-6")
        run = engine.run(self.cid)

        def say(text):
            run.send(text)
            self.until(lambda: run.state == "idle", 90)
        say("Make it")
        kinds = [(i["kind"], i["data"].get("text", "")[:200]) for i in self.box.store.items(self.cid)]
        self.assertEqual([k for k, _ in kinds], ["user", "reasoning", "tool", "text"], kinds)
        self.assertEqual(self.out("cat /workspace/x"), "made")
        self.box._docker("restart", "-t", "1", c)  # as when Docker starts again
        with open(self.link.folder + "/script.json", "w") as f:
            json.dump(script[2:], f)
        docker("exec", "-d", c, "python", "/tests/fake_claude.py", "/data/script.json", "/data/seen.jsonl")
        time.sleep(1.5)
        say("And?")
        self.assertEqual([i["data"]["text"] for i in self.box.store.items(self.cid) if i["kind"] == "text"][-1], "Second answer.")
        time.sleep(0.5)
        with open(self.link.folder + "/seen.jsonl") as f:
            seen = [json.loads(line)["body"] for line in f]
        tools = {t["name"] for r in seen for t in r["tools"]}
        self.assertTrue(all(t.startswith("mcp__work__") for t in tools), tools)  # none of its own
        self.assertIn("It is made.", json.dumps(seen[-1]["messages"]))  # it went on where it was
        self.assertEqual(engine.chat_info(self.box.chat(self.cid))["model"], "claude:claude-opus-5-6")
        self.assertEqual(engine.chat_info(self.box.chat(self.cid))["cost"], 0)
        said = lambda: [p for p in glob.glob(self.link.folder + "/claude/projects/*/*.jsonl") if "It is made." in open(p).read()]
        self.assertTrue(said())
        engine.delete(self.cid, keep_archive=False)
        self.until(lambda: not said() and "qubane-" + self.cid not in open(self.link.folder + "/work/sessions.json").read())
        self.links.close()
        self.assertEqual(docker("ps", "-q", "--filter", "name=" + c), "")

    def test_not_signed_in(self):
        with self.assertRaises(ModelError) as e:
            self.link.models()
        self.assertIn("Sign in again", self.link.explain(e.exception))
