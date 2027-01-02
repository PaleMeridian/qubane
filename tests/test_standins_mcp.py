"""Qubane's own clients against the stand-ins for MCP servers, web search and web pages: everything that exists in the wild.
What Qubane gets wrong is marked with expectedFailure, and says what happens instead."""

import json
import os
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.parse
from unittest import mock

from qubane import inside, mcp, tools
from qubane.sandbox import SandboxError
from tests import fake_mcp
from tests.fake_mcp import BROKEN, LEGACY, LOGINS, SETS, USUAL, WAYS, FakeMCP
from tests.fake_web import LEADS, FakeExa, FakeSite
from tests.test_chat import Base
from tests.test_mcp import WithServers
from tests.test_sandbox import INSTALLED, OneChat

WRONG_ADDRESS = "Is this the right address"


class Online(unittest.TestCase):
    """mcp.Online alone."""
    root = "oauth"

    def setUp(self):
        self.fake = FakeMCP(root=self.root)
        self.addCleanup(self.fake.close)

    def reach(self, *where, **headers):
        c = mcp.Online(self.fake.at(*where), lambda: headers)
        c.begin()
        return c

    def call(self, c, name, **given):
        return c.call(next(t for t in c.tools() if t["name"] == name), given)

    def said(self, c, name, **given):
        return c.call(next(t for t in USUAL_AS_READ if t["name"] == name), given)["content"][0]["text"]

    def shortly(self, seconds=1):
        """No answer may take longer than this."""
        real = mcp.Online.post
        patch = mock.patch.object(mcp.Online, "post", lambda c, body, timeout, more: real(c, body, min(timeout, seconds), more))
        patch.start()
        self.addCleanup(patch.stop)

    def test_every_way_of_speaking(self):
        for way, rules in WAYS.items():
            if way in ("newer", "newer-greeting", "key"):
                continue
            with self.subTest(way):
                c = self.reach(way)
                self.assertEqual((c.old, len(c.tools())), (None if rules.get("new") else rules.get("version", LEGACY[0]), len(USUAL)))
                self.assertEqual(self.said(c, "echo", message=" ü 🙂\n"), "You said:  ü 🙂\n")
                self.assertEqual(self.said(c, "query", region="Köln "), 'query was called with {"region": "Köln "}')
                self.assertEqual(self.said(c, "progress"), "All steps are done.")
                self.assertEqual(bool(c.session), bool(rules.get("sessions") and not rules.get("new")))

    def test_versions_that_are_too_new(self):
        for way in ("newer", "newer-greeting"):
            with self.subTest(way), self.assertRaisesRegex(mcp.Wrong, "version of MCP that Qubane doesn't know"):
                self.reach(way)

    def test_a_key_instead_of_a_sign_in(self):
        with self.assertRaises(mcp.SignIn):
            self.reach("key")
        self.assertIn("stand-in-key", self.said(self.reach("key", Authorization="Bearer stand-in-key"), "key"))

    def test_lists_of_tools(self):
        with self.assertLogs("qubane", "WARNING") as logged:
            hard = self.reach("mcp", "hard").tools()
        self.assertIn("wrong_header", str(logged.output))
        self.assertEqual([t["name"] for t in hard], [t["name"] for t in SETS["hard"][:-1]])
        for t in hard:
            json.dumps(mcp.plain(t["input"]))
            self.assertIn("was called with", self.reach("mcp", "hard").call(t, {})["content"][0]["text"])  # also Mcp-Name with letters that no header has
        self.assertEqual(mcp.plain(hard[0]["input"])["$defs"]["Page"]["properties"]["title"], {"type": "string"})
        self.assertEqual([t["name"] for t in self.reach("mcp", "odd").tools()], ["no-schema", "null-schema", "list-schema", "fine"])
        self.assertEqual([len(self.reach(way, "many").tools()) for way in ("mcp", "sessions")], [200, 200])
        self.assertEqual((self.reach("mcp", "none").tools(), len(self.reach("mcp", "endless").tools())), ([], 50))

    def test_what_is_no_server(self):
        self.shortly()
        for how, said in {"403": "status 403", "404": "status 404", "429": "Too many requests", "500": "Internal server error", "502": "status 502", "503": "status 503", "html": WRONG_ADDRESS, "html-404": "status 404",
                          "text": WRONG_ADDRESS, "empty": WRONG_ADDRESS, "not-mcp": WRONG_ADDRESS, "moved": "leads to another one: .*/mcp$", "moved-away": "leads to another one: https://elsewhere", "hang": "didn't answer within 1 seconds", "drip": "didn't finish its answer within 1 seconds"}.items():
            self.assertIn(how, BROKEN)
            with self.subTest(how), self.assertRaisesRegex(mcp.Wrong, said):
                self.reach("broken", how)
        with self.assertRaises(mcp.SignIn):
            self.reach("broken", "401")
        with self.assertRaisesRegex(mcp.Wrong, "older kind that ends in /sse doesn't work here"):
            self.reach("sse")

    def test_a_server_asks_for_something(self):
        old, new = self.reach("sessions"), self.reach("events")
        for what in ("sampling", "roots", "elicitation"):  # Qubane doesn't offer them, and the server says so
            self.assertRegex(self.said(old, "ask", what=what), "^Client does not support")
            with self.assertRaisesRegex(mcp.Wrong, "missing a required capability"):
                self.said(new, "ask", what=what)
        with self.assertRaisesRegex(mcp.Wrong, "asks for more before it goes on.*Which account should it be"):
            self.said(new, "ask", what="elicitation", anyway=True)

    def test_a_ping_in_the_middle_of_a_call(self):
        for way in ("sessions", "2025-03-26"):
            self.assertEqual(self.said(self.reach(way), "ask", what="ping"), "The answer was {}")
        self.assertIn("not supported", self.said(self.reach("sessions"), "ask", what="roots", anyway=True))

    def test_a_session_that_is_gone(self):
        c = self.reach("sessions-bare")
        self.fake.end_sessions()
        self.assertEqual(self.said(c, "echo", message="x"), "You said: x")
        c = self.reach("sessions-400")  # not what the specification says, so nothing can be known from it
        self.fake.end_sessions()
        with self.assertRaisesRegex(mcp.Wrong, "No valid session ID"):
            self.said(c, "echo", message="x")

    def test_a_session_that_is_gone_with_a_reason(self):
        """Both SDKs say it as status 404 with an error of the protocol."""
        c = self.reach("sessions")
        self.fake.end_sessions()
        self.assertEqual(self.said(c, "echo", message="x"), "You said: x")

    def test_broken_connections(self):
        for way in ("events", "sessions"):
            with self.subTest(way), self.assertRaisesRegex(mcp.Wrong, "broke off"):
                self.said(self.reach(way), "cut")
        self.assertGreater(len(self.said(self.reach("events"), "huge")), 2999999)
        with mock.patch.object(mcp, "MOST", 1 << 20):
            for way in ("mcp", "events"):
                with self.subTest(way), self.assertRaisesRegex(mcp.Wrong, "too large"):
                    self.said(self.reach(way), "huge")

    def test_a_broken_connection_without_events(self):
        with self.assertRaisesRegex(mcp.Wrong, "broke off"):
            self.said(self.reach("mcp"), "cut")

    def test_a_call_that_takes_too_long(self):
        clients = {way: self.reach(way) for way in ("mcp", "events", "sessions")}
        self.shortly()
        for way, c in clients.items():
            with self.subTest(way), self.assertRaisesRegex(mcp.Wrong, "didn't (answer|finish its answer) within 1 seconds. The call may have been carried out"):
                self.said(c, "hang")

    def test_a_server_that_is_down_for_a_moment(self):
        for how in ("502", "503"):
            with self.subTest(how), self.assertRaisesRegex(mcp.Wrong, "status %s, so it's probably down or busy. Try again later.$" % how):
                self.reach("broken", how)
        with self.assertRaisesRegex(mcp.Wrong, "often ends in /mcp"):  # where that can help
            self.reach("broken", "html-404")



USUAL_AS_READ = [{"name": t["name"], "input": t["inputSchema"]} for t in USUAL]


class Running(unittest.TestCase):
    """mcp.Program alone, with the command lines that can be pasted into the settings."""

    def start(self, kind, *more, **keys):
        p = mcp.Program([sys.executable, fake_mcp.__file__, kind, *more], keys, lambda: None)
        self.addCleanup(p.close)
        p.begin()
        return p

    def said(self, p, name, **given):
        return p.call({"name": name}, given)["content"][0]["text"]

    def test_programs(self):
        for kind, old in (("usual", None), ("new-only", None), ("handshake", LEGACY[0]), ("rubbish", None), ("asks", None), ("talks", None)):
            with self.subTest(kind):
                p = self.start(kind)
                self.assertEqual((p.old, len(p.tools())), (old, len(USUAL)))
                self.assertEqual(self.said(p, "echo", message="ü 🙂"), "You said: ü 🙂")
                self.assertEqual(self.said(p, "progress"), "All steps are done.")
        self.assertEqual(self.said(self.start("handshake"), "ask", what="ping"), "The answer was {}")
        self.assertIn("not supported", self.said(self.start("handshake"), "ask", what="roots", anyway=True))
        self.assertEqual(len(self.start("usual", "many").tools()), 200)
        self.assertEqual(self.said(self.start("key", STAND_IN_KEY="abc"), "key"), "The key is abc.")

    def test_programs_that_do_not_work(self):
        for kind, said in (("dies-at-once", "(?s)ended. It said last.*Cannot find module"), ("key", "STAND_IN_KEY environment variable is required"), ("newer", "speaks 2026-07-28 and later"), ("newer-greeting", "version of MCP that Qubane doesn't know: 2027-06-30")):
            with self.subTest(kind), self.assertRaisesRegex(mcp.Wrong, said):
                self.start(kind)
        with mock.patch.object(mcp, "HELLO", 2), self.assertRaisesRegex(mcp.Wrong, "didn't answer as an MCP server within 2 seconds"):
            self.start("never-ready")
        p = self.start("dies")
        with self.assertRaisesRegex(mcp.Wrong, "(?s)ended.*out of memory"):
            self.said(p, "echo", message="x")
        self.assertFalse(p.alive())
        p = self.start("usual")
        with self.assertRaisesRegex(mcp.Wrong, "ended without saying why"):
            self.said(p, "cut")

    def test_one_that_is_slow_to_start(self):
        self.assertEqual(self.said(self.start("slow-start"), "echo", message="x"), "You said: x")

    def test_one_that_ends_when_it_does_not_get_the_old_greeting(self):
        with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as started:
            p = self.start("strict")
            self.assertEqual((p.old, self.said(p, "echo", message="x"), started.call_count), (LEGACY[0], "You said: x", 2))
            for kind in ("dies-at-once", "key"):  # broken ones aren't tried again, and say why
                started.reset_mock()
                with self.assertRaisesRegex(mcp.Wrong, "Cannot find module|is required"):
                    self.start(kind)
                self.assertEqual(started.call_count, 1)
        with self.assertRaisesRegex(mcp.Wrong, "(?s)ended. It said last.*can't initialize the database"):  # it sounds like it, and isn't
            p = mcp.Program(["sh", "-c", "echo \"can't initialize the database\" >&2; exit 1"], {}, lambda: None)
            self.addCleanup(p.close)
            p.begin()


class SigningIn(WithServers):
    def setUp(self):
        super().setUp()
        self.fake = FakeMCP()
        self.addCleanup(self.fake.close)

    def add(self, name, fake=None, **more):
        fake = fake or self.fake
        sid = self.servers.save(dict({"name": name, "address": fake.at("login/" + name) if name != "root" else fake.at("")}, **more))
        self.looked(sid)
        return sid

    def enter(self, sid, press="allow", fake=None):
        back = (fake or self.fake).allow(self.servers.sign_in(sid), press)
        self.assertTrue(back.startswith("http://localhost:%d/signed-in?" % self.servers.port), back)
        self.servers.signed_in(back.partition("?")[2])
        self.looked(sid)

    def said(self, sid, name="echo", **given):
        s = self.servers.get(sid)
        return self.servers.call(sid, next(t for t in s["tools"] if t["name"] == name), given or {"message": "x"}, "")[0]

    def shown(self, sid):
        return next(s for s in self.servers.shown() if s["id"] == sid)

    def test_every_sign_in_that_works(self):
        never = ("document", "iss-missing", "iss-wrong", "no-pkce", "other-server", "other-issuer", "not-found", "late", "steps")
        for name in LOGINS:
            if name in never:
                continue
            with self.subTest(name):
                sid = self.add(name, **({"client": "made-with-secret", "client_secret": "stand-in-secret"} if name == "by-hand" else {}))
                self.assertEqual((self.shown(sid)["sign_in"], self.shown(sid)["problem"], self.shown(sid)["tools"]), (True, "", []))
                self.enter(sid)
                self.assertEqual((self.shown(sid)["signed_in"], self.shown(sid)["problem"], len(self.shown(sid)["tools"])), (True, "", len(USUAL)))
                self.assertEqual(self.said(sid), "You said: x")
                for _ in range(2):  # each time with the refresh token of the time before
                    self.fake.expire()
                    if name == "no-refresh":
                        self.assertRaises(mcp.SignIn, self.said, sid)
                    else:
                        self.assertEqual(self.said(sid), "You said: x")
                self.assertEqual(self.shown(sid)["sign_in"], name == "no-refresh")

    def test_sign_ins_that_must_not_work(self):
        for name, why in {"document": "enter its client ID here", "iss-missing": "came from another sign-in service", "iss-wrong": "came from another sign-in service", "no-pkce": "PKCE",
                          "other-server": "meant for another server: https://elsewhere.example/mcp", "other-issuer": "doesn't say where"}.items():
            with self.subTest(name):
                sid = self.add(name)
                self.assertRaisesRegex(SandboxError, why, self.enter, sid)
                self.assertFalse(self.shown(sid)["signed_in"])
        alone = FakeMCP(root=None)
        self.addCleanup(alone.close)
        self.assertRaisesRegex(SandboxError, "add that as a header", self.servers.sign_in, self.add("not-found", alone))

    def test_the_host_as_an_openid_service(self):
        alone = FakeMCP(root="openid")
        self.addCleanup(alone.close)
        sid = self.add("root", alone)
        self.enter(sid, fake=alone)
        self.assertEqual(self.said(sid), "You said: x")

    def test_deny(self):
        sid = self.add("usual")
        with self.assertRaisesRegex(SandboxError, "Signing in didn't work: The user said no"):
            self.enter(sid, "deny")
        self.enter(sid)  # and then it can be tried again
        self.assertEqual(self.said(sid), "You said: x")

    def test_only_a_call_wants_a_sign_in(self):
        sid = self.add("late")
        self.assertEqual((self.shown(sid)["sign_in"], len(self.shown(sid)["tools"])), (False, len(USUAL)))
        self.assertRaises(mcp.SignIn, self.said, sid)
        self.assertTrue(self.shown(sid)["sign_in"])
        self.enter(sid)
        self.assertEqual(self.said(sid), "You said: x")

    def test_what_happens_later(self):
        sid = self.add("usual")
        self.enter(sid)
        self.fake.expire()
        out = []
        calls = [threading.Thread(target=lambda: out.append(self.said(sid))) for _ in range(6)]  # all at once, with a refresh token that works once
        [t.start() for t in calls]
        [t.join(20) for t in calls]
        self.assertEqual(out, ["You said: x"] * 6)
        on, off = self.fake.switches["sign-in service down"]
        self.fake.expire()
        on()
        self.assertRaisesRegex(mcp.Wrong, "status 503", self.said, sid)
        off()
        self.assertEqual(self.said(sid), "You said: x")  # that didn't sign you out
        self.fake.revoke()
        self.assertRaises(mcp.SignIn, self.said, sid)
        self.assertTrue(self.shown(sid)["sign_in"])
        self.enter(sid)
        self.assertEqual(self.said(sid), "You said: x")

    def test_a_service_that_has_forgotten_qubane(self):
        """After a restart many servers no longer know who registered."""
        sid = self.add("usual")
        self.enter(sid)
        self.fake.forget()
        self.assertRaises(mcp.SignIn, self.said, sid)
        try:
            self.enter(sid)
        except urllib.error.HTTPError as e:
            with e:
                self.fail(e.read().decode())
        self.assertEqual(self.said(sid), "You said: x")

    def test_a_tool_that_wants_more_than_was_allowed(self):
        """A server may name only what was missing. The new sign-in asks for that and for what there was."""
        sid = self.add("steps")
        self.enter(sid)
        asked = lambda: urllib.parse.parse_qs(urllib.parse.urlsplit(self.servers.sign_in(sid)).query)["scope"]
        self.assertRaisesRegex(mcp.SignIn, "needs more access than you allowed", self.said, sid, "write", text="a")
        self.assertEqual((self.shown(sid)["sign_in"], self.shown(sid)["signed_in"], len(self.shown(sid)["tools"])), (True, True, len(USUAL)))
        for _ in range(2):  # the others go on, also with a new token
            self.assertEqual(self.said(sid), "You said: x")
            self.fake.expire()
        self.assertTrue(self.shown(sid)["sign_in"])
        self.assertEqual(asked(), ["read write"])
        self.enter(sid)
        self.assertEqual((self.said(sid, "write", text="b"), self.said(sid), self.shown(sid)["sign_in"]), ("Written: b", "You said: x", False))
        self.fake.revoke()
        self.assertRaises(mcp.SignIn, self.said, sid)
        self.assertEqual(asked(), ["read write"])  # also after that has ended
        self.servers.sign_out(sid)
        self.looked(sid)
        self.assertEqual(asked(), ["read"])

    def test_more_than_an_earlier_version_asked_for(self):
        """It didn't keep what that was. A new sign-in must not lose it."""
        sid = self.add("steps")
        self.enter(sid)
        auth = self.servers.get(sid)["auth"]
        self.box.store.set_server(sid, auth={k: v for k, v in auth.items() if k != "scopes"})
        for _ in range(2):
            self.assertRaises(mcp.SignIn, self.said, sid, "write", text="a")
        self.enter(sid)
        self.assertEqual((self.said(sid, "write", text="b"), self.said(sid), self.servers.get(sid)["auth"]["scopes"]), ("Written: b", "You said: x", "read write"))
        self.assertNotIn("before", self.servers.get(sid)["auth"])

    def test_a_scope_that_is_gone(self):
        """What you allowed once may not exist any more. That must not block every later sign-in."""
        sid = self.add("steps")
        self.enter(sid)
        auth = self.servers.get(sid)["auth"]
        self.box.store.set_server(sid, auth=dict(auth, scopes="read old"))
        with self.assertRaisesRegex(SandboxError, "Unknown scope"):
            self.enter(sid)
        self.enter(sid)
        self.assertEqual(self.said(sid), "You said: x")


class Results(WithServers):
    """What the model is told of a result."""

    def setUp(self):
        super().setUp()
        self.fake = FakeMCP()
        self.addCleanup(self.fake.close)
        self.sid = self.servers.save({"name": "Desk", "address": self.fake.at("events"), "secrets": {"X-Key": "very-secret"}})
        self.looked(self.sid)

    def result(self, name, **given):
        return self.servers.call(self.sid, next(t for t in self.servers.get(self.sid)["tools"] if t["name"] == name), given, "")

    def test_results(self):
        for name, text, pictures, failed in (("picture", "Here it is.", 1, False), ("sound", "[It also gave audio/wav, which can't be shown here.]", 0, False), ("note", "[note://1]\n# A note\nBuy milk.", 0, False),
                                             ("file", "[It also gave application/pdf, which can't be shown here.]", 0, False), ("link", "[Link: main.rs, file:///src/main.rs]\n[Link: A page, https://example.com/a]", 0, False),
                                             ("weather", '{"degrees": 22.5, "sky": "cloudy"}', 0, False), ("table", '[{"id": 1, "name": "Ada"}, {"id": 2, "name": "Grace"}]', 0, False), ("nothing", "", 0, False), ("fail", "The file isn't there.", 0, True)):
            with self.subTest(name):
                got = self.result(name)
                self.assertEqual((got[0], len(got[1]), got[2]), (text, pictures, failed))
        self.assertRaisesRegex(mcp.Wrong, "It said: Invalid arguments", self.result, "refuse")
        self.assertIn("[key]", self.result("key")[0])
        self.assertNotIn("very-secret", self.result("key")[0])

    def test_more_pictures_than_can_be_shown(self):
        text, pictures, _ = self.result("picture", count=7)
        self.assertEqual((text, len(pictures)), ("Here it is.\n[It gave 7 pictures. Only the first 5 are shown to you.]", 5))
        self.assertEqual(self.result("picture", count=5)[0], "Here it is.")

    def test_in_a_chat(self):
        self.servers.use(self.cid, self.sid, True)
        self.say("Go", [self.use(tool="huge")], [self.use(tool="nothing")], [self.use(tool="sly")], [("text", "Done.")])
        told = json.dumps([m for m in self.body()["messages"]])
        self.assertTrue("Cut off here. It was 3000000 characters" in told and "The report is ready" in told, told[:3000])
        self.assertEqual([i["state"] for i in self.items("tool")], ["done"] * 3)

    def test_a_server_with_new_tools(self):
        self.servers.use(self.cid, self.sid, True)
        self.fake.change()
        self.say("Go", [self.use(action="look", tool="fresh")], [self.use(tool="fresh")], [("text", "ok")])
        self.assertIn("fresh was called with", json.dumps(self.body()["messages"][-1]))

    def test_a_tool_that_wants_another_header_now(self):
        """The specification says to ask for the tools again when the server answers "header mismatch" (-32020), and to try once more."""
        self.fake.change()
        self.assertIn("was called with", self.result("query", region="eu", query="a")[0])
        asked = len(self.fake.requests)
        self.assertIn("was called with", self.result("query", region="eu", query="b")[0])
        self.assertEqual(len(self.fake.requests), asked + 1)  # now it's known

    def test_a_tool_that_no_longer_only_reads(self):
        """It was allowed without a question because it only read. As something else it's not called again by itself."""
        self.fake.change()
        with mock.patch.object(fake_mcp, "CHANGED", dict(fake_mcp.CHANGED, annotations={})):
            with self.assertRaisesRegex(mcp.Wrong, "It said: Mcp-Param-Query"):
                self.result("query", region="eu", query="a")
        self.assertEqual(next(t["rule"] for t in self.servers.shown()[0]["tools"] if t["name"] == "query"), "ask")

    def test_while_it_does_not_work(self):
        for state, said in (("down", "status 503"), ("too many requests", "Too many requests"), ("broken", "Internal server error")):
            on, off = self.fake.switches[state]
            on()
            with self.subTest(state), self.assertRaisesRegex(mcp.Wrong, said):
                self.result("echo", message="x")
            off()
        self.assertEqual(self.result("echo", message="x")[0], "You said: x")


class Searching(Base):
    def setUp(self):
        super().setUp()
        self.exa = FakeExa()
        self.addCleanup(self.exa.close)
        self.settings.save({"exa_url": self.exa.url})

    def search(self, query, **given):
        return self.engine.tools.run(self.cid, "websearch", dict(given, query=query), None, threading.Event())

    def test_results(self):
        text, extra = self.search("How do tides work?", results=4, goal="Times")
        self.assertIn("Title: How tides work\nURL: https://example.com/tides\n", text)
        self.assertEqual([(l["title"], l["url"]) for l in extra["links"]], [("How tides work", "https://example.com/tides"), ("https://example.org/no-title?a=1&b=2",) * 2, ("Größe: 漢字 🙂", "https://example.net/%C3%BC"), ("A page that wants something", "https://example.com/sly")])
        self.assertEqual((self.exa.seen[-1]["count"], self.exa.seen[-1]["key"]), (4, None))
        self.assertIn("No search results found", self.search("nothing")[0])
        self.settings.save({"exa_key": "k1"})
        self.exa.state = "used up"  # that is only for who has no key
        self.assertIn("tides", self.search("tides")[0])
        self.assertEqual(self.exa.seen[-1]["key"], "k1")

    def test_what_goes_wrong(self):
        for state, said in (("used up", "daily limit.*add an Exa key in Settings"), ("used up inside", "daily limit.*add an Exa key in Settings"), ("error", "The search failed"), ("wrong key", "Invalid API key"), ("refuses", "said: Internal server error"), ("garbage", "could not be read"), ("down", "status 502")):
            on, off = self.exa.switches[state]
            on()
            with self.subTest(state), self.assertRaisesRegex(tools.Failed, said):
                self.search("x")
            off()
        self.exa.close()
        self.assertRaisesRegex(tools.Failed, "can't be reached", self.search, "x")

    def test_two_searches_at_once_are_not_the_daily_limit(self):
        """Exa also answers 429 for more than two searches in a second, with Retry-After: 1."""
        self.exa.state = "too fast once"
        self.assertIn("tides", self.search("tides")[0])
        self.assertEqual(len(self.exa.seen), 2)
        self.exa.state = "too fast"
        self.assertRaisesRegex(tools.Failed, "too many searches at once", self.search, "x")
        self.assertEqual(len(self.exa.seen), 5)
        stop = threading.Event()
        with mock.patch.object(tools.time, "sleep", lambda seconds: stop.set()):  # you press stop while it waits
            self.assertRaisesRegex(tools.Failed, "Stopped", self.engine.tools.run, self.cid, "websearch", {"query": "x"}, None, stop)
        self.assertEqual(len(self.exa.seen), 6)
        self.exa.state = "used up"
        self.assertRaisesRegex(tools.Failed, "daily limit", self.search, "x")
        self.assertEqual(len(self.exa.seen), 7)


class Reading(Base):
    """webfetch with the program that runs in the container, here without one."""

    def setUp(self):
        super().setUp()
        self.site = FakeSite()
        self.addCleanup(self.site.close)

        def python(cid, code, url, check=True, timeout=180):  # as Sandbox._docker
            try:
                return subprocess.run([sys.executable, "-I", "-c", code, url], capture_output=True, timeout=min(timeout, self.longest), env={"PYTHONUTF8": "1"})
            except subprocess.TimeoutExpired:
                raise SandboxError("Docker didn't answer in time (docker exec).")
        self.longest = 60
        patch = mock.patch.object(self.box, "_python", python)
        patch.start()
        self.addCleanup(patch.stop)

    def read(self, path, **given):
        return self.engine.tools.run(self.cid, "webfetch", dict(given, url=self.site.url + path), None, threading.Event())[0]

    def test_pages(self):
        for path, *there in (("/plain", "A plain page", "# Welcome", "**plain**", "/long?x=1&y=2)", "[image: red and blue]", "- One\n- Two\n  1. Inside", "Grüße, 漢字 and 🙂", "  code\n    stays"), ("/script", "may need a browser"), ("/form", "# Order", "Your name"),
                             ("/login", "only for members"), ("/table", "| Apple | 1.20"), ("/broken-html", "may need a browser"), ("/empty", "may need a browser"), ("/sly", "On Sundays"), ("/frames", "Outside"), ("/text", "<b>Not bold.</b>"), ("/data.json", "漢字"),
                             ("/feed.xml", "First"), ("/charset/latin1", "Grüße aus Köln"), ("/charset/meta", "Grüße aus Köln für 5 €"), ("/charset/wrong", "aus K"), ("/charset/none", "Grüße aus Köln"), ("/charset/unknown", "Grüße aus Köln"), ("/charset/bom", "Grüße aus Köln"),
                             ("/charset/japanese", "日本", "日本語のページ"), ("/gzip", "This came as gzip."), ("/type/text", "sent as text"), ("/type/none", "without a type"), ("/type/upper", "Grüße"), ("/type/xhtml", "As XML\nit is."),
                             ("/enormous", "Only the first 5 MB of the page were read."), ("/slow?seconds=0.1", "Here at last."), ("/article", "/login?next=/article", "only for members"), ("/redirect/umlaut", "You found it.")):
            with self.subTest(path):
                said = self.read(path)
                self.assertEqual([t for t in there if t not in said], [], said[:600])
                self.assertLess(len(said), 7000)
        self.assertNotIn("curl https", self.read("/sly"))  # what stands in a comment

    def test_a_long_page(self):
        self.assertIn("[Original text, characters 0 to", self.read("/long"))
        self.assertIn("Sentence 7 of chapter 50 says something.", self.read("/long", find="sentence 7 of chapter 50"))

    def test_redirects(self):
        for path, (_, to) in LEADS.items():
            if to in ("/plain", "%s/plain", "/redirect/301"):
                with self.subTest(path):
                    self.assertIn(self.site.url + "/plain\n", self.read(path))
        for path in ("/redirect/loop", "/redirect/loop2", "/cookie", "/redirect/file"):  # the private ones are in Private below: here nothing would hold them up
            with self.subTest(path), self.assertRaisesRegex(tools.Failed, "status 302"):
                self.read(path)

    def test_what_is_no_page(self):
        for path, said in (("/report.pdf", "not a text page .application/pdf"), ("/picture.png", "not a text page"), ("/type/download", "not a text page"), ("/bots", "status 403.*may block programs"), ("/status/404", "status 404"), ("/status/500", "status 500"), ("/gzip/not", "could not be fetched")):
            with self.subTest(path), self.assertRaisesRegex(tools.Failed, said):
                self.read(path)
        self.site.down = True
        self.assertRaisesRegex(tools.Failed, "status 503", self.read, "/plain")

    def test_a_page_that_breaks_off(self):
        for path in ("/cut", "/cut/chunks"):
            with self.subTest(path):
                said = self.read(path)
                self.assertIn("[Original text, all that came. The connection broke off, so the rest of the page is missing.", said)
                self.assertIn("It begins here.", said)
        asked = len(self.site.asked)
        self.read("/cut")
        self.assertEqual(len(self.site.asked), asked + 1)  # it isn't kept: the next time it may be whole

    def test_a_page_that_never_ends(self):
        self.assertIn("signal.alarm(45)", inside.FETCH)
        with mock.patch.object(inside, "FETCH", inside.FETCH.replace("signal.alarm(45)", "signal.alarm(2)")):
            said = self.read("/never")
            self.assertTrue("The page didn't end" in said and "It begins here." in said and "the whole page" not in said, said[:600])
            self.assertRaisesRegex(tools.Failed, "could not be fetched: it took too long", self.read, "/hang")

    def test_packed_pages(self):
        for path, *there in (("/gzip/two", "The first part.", "The second part."), ("/gzip/upper", "This came as GZIP."), ("/gzip/end", "This came as gzip."), ("/deflate", "This came as deflate."), ("/deflate/raw", "This came as deflate.")):
            with self.subTest(path):
                said = self.read(path)
                self.assertEqual([t for t in there if t not in said], [], said[:600])
        self.assertRaisesRegex(tools.Failed, "packed in a way that can't be read here .br.", self.read, "/brotli")
        out = subprocess.run([sys.executable, "-I", "-c", inside.FETCH, self.site.url + "/gzip/bomb"], capture_output=True, env={"PYTHONUTF8": "1"}).stdout
        self.assertTrue(10 << 20 < len(out) <= (20 << 20) + 200 and b'"cut": true' in out[:200], len(out))


@unittest.skipUnless(INSTALLED, "set QUBANE_TESTS=1 to run these")
class Private(OneChat):
    def test_a_page_that_leads_to_a_private_address(self):
        """The site runs in the container, and sends whoever comes to the home network."""
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_web.py"), "rb") as f:
            self.box.write_file(self.cid, "/workspace/fake_web.py", f.read())
        self.out("python3 /workspace/fake_web.py 8000 >/tmp/log 2>&1 & for n in $(seq 50); do curl -s localhost:8000/plain && break; sleep 0.2; done")
        t = tools.Tools(self.box)
        fetch = lambda path: t.run(self.cid, "webfetch", {"url": "http://localhost:8000" + path}, None, threading.Event())[0]
        self.assertIn("Welcome", fetch("/plain"))
        for path in ("/redirect/private", "/redirect/metadata", "/redirect/this-pc"):
            with self.subTest(path), self.assertRaisesRegex(tools.Failed, "could not be fetched"):
                fetch(path)


if __name__ == "__main__":
    unittest.main()
