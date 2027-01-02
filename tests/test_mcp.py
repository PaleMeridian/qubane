"""MCP servers, online and as programs, in both versions of the protocol."""

import base64
import json
import os
import sys
import time
import unittest
from unittest import mock
import unittest.mock
import urllib.error
import urllib.parse
import urllib.request

from qubane import mcp
from qubane.sandbox import Sandbox, SandboxError
from tests import fake_mcp
from tests.fake_mcp import Fake
from tests.test_chat import Base

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_mcp.py")


class Speaking(unittest.TestCase):
    def program(self, kind):
        self.p = mcp.Program([sys.executable, HERE, kind], {}, lambda: None)
        self.addCleanup(self.p.close)
        self.p.begin()
        return self.p

    def test_programs(self):
        for kind, old in (("new", None), ("old", "2025-06-18")):
            p = self.program(kind)
            tools = p.tools()
            self.assertEqual((p.old, [t["name"] for t in tools]), (old, ["add", "send", "where"]))  # "bad" is left out
            self.assertEqual(p.call(tools[0], {"a": 1, "b": 2})["content"][0]["text"], "The sum is 3")
            with self.assertRaisesRegex(mcp.Wrong, "Unknown tool"):
                p.call({"name": "nothing", "input": {}}, {})
        with self.assertRaisesRegex(mcp.Wrong, "(?s)ended. It said last.*no key was given"):
            self.program("broken")

    def test_a_program_that_ignores_the_new_greeting(self):
        began = time.time()
        self.assertEqual(self.program("silent").old, "2025-06-18")
        self.assertLess(time.time() - began, 15)

    def test_online(self):
        for kind, old in (("new", None), ("old", "2025-11-25")):
            fake = Fake(kind)
            self.addCleanup(fake.close)
            c = mcp.Online(fake.url, lambda: {"X-Key": "k1"})
            c.begin()
            tools = c.tools()
            self.assertEqual((c.old, [t["name"] for t in tools], tools[0]["reads"], tools[1]["reads"]), (old, ["add", "send", "where"], True, False))
            self.assertEqual(c.call(tools[0], {"a": 40, "b": 2})["content"][0]["text"], "The sum is 42")
            self.assertEqual(fake.seen[-1][1]["X-Key"], "k1")
            if old:  # the server was started again and knows nothing of the session
                fake.sessions.clear()
                self.assertEqual(c.call(tools[0], {"a": 1, "b": 1})["content"][0]["text"], "The sum is 2")

    def test_an_answer_that_ends_before_the_result(self):
        c = self.reply(b"id: e1\nretry: 500\ndata: \n\n", kind="text/event-stream")
        with self.assertRaisesRegex(mcp.Wrong, "ended before the result.*may have been carried out"):
            c.call({"name": "add", "input": {}}, {})

    def test_what_is_not_a_server(self):
        fake = Fake("moved")
        self.addCleanup(fake.close)
        with self.assertRaisesRegex(mcp.Wrong, "elsewhere.example"):
            mcp.Online(fake.url, dict).begin()
        self.assertTrue(all("elsewhere" not in str(h) for _, h in fake.seen))
        with self.assertRaisesRegex(mcp.Wrong, "can't be reached"):
            mcp.Online("http://127.0.0.1:9/mcp", dict).begin()
        for url in ("http://example.com/mcp", "ftp://x/y", "https://a:b@example.com", "https://x/ y", "nothing"):
            with self.assertRaises(mcp.Wrong, msg=url):
                mcp.address(url)

    def reply(self, *parts, kind="application/json", pause=0):
        """An online server that says exactly this, whatever it's asked."""
        fake = Fake("new")
        self.addCleanup(fake.close)

        def before(h, body):
            h.send_response(200)
            h.send_header("Content-Type", kind)
            h.end_headers()
            try:
                for part in parts:
                    h.wfile.write(part(json.loads(body)) if callable(part) else part)
                    h.wfile.flush()
                    time.sleep(pause)
            except OSError:
                pass
            return True
        fake.before = before
        return mcp.Online(fake.url, dict)

    def test_servers_that_misbehave(self):
        with unittest.mock.patch("qubane.mcp.MOST", 1 << 20):
            for kind in ("application/json", "text/event-stream"):
                with self.assertRaisesRegex(mcp.Wrong, "too large|isn't MCP"):
                    self.reply(*[b"data: " + b"x" * (1 << 20)] * 3, kind=kind).send("tools/list", {}, 20)
        began = time.time()
        for kind in ("application/json", "text/event-stream"):  # always a little more, and never the end
            with self.assertRaises(mcp.Wrong):
                self.reply(*[b": x\n"] * 200, kind=kind, pause=0.1).send("tools/list", {}, 1)
        self.assertLess(time.time() - began, 6)
        pages = []
        c = self.reply(lambda m: pages.append(1) or json.dumps({"id": m["id"], "result": {"tools": [], "nextCursor": "more"}}).encode())
        self.assertEqual((c.tools(), len(pages)), ([], 50))
        c = self.reply(lambda m: ('{"id": %d, "result": {"content": [{"type": "text", "text": "cut \\ud83d off \\ud83d\\ude00"}]}}' % m["id"]).encode())
        self.assertEqual(c.send("tools/call", {"name": "x", "arguments": {}}, 5, {"input": {}})["content"][0]["text"], "cut \ufffd off \U0001f600")
        with self.assertRaises(mcp.Wrong):
            self.reply(b"[" * 100000).send("tools/list", {}, 5)

    def test_a_program_that_does_not_listen(self):
        p = mcp.Program([sys.executable, HERE, "deaf"], {}, lambda: None)
        n, place = p.ask("tools/call", {"text": "x" * (4 << 20)})
        with self.assertRaisesRegex(mcp.Wrong, "didn't answer"):
            p.result(n, place, 1)
        began = time.time()
        p.close()
        self.assertLess(time.time() - began, 5)

    def test_headers(self):
        self.assertEqual([mcp.in_header(v) for v in ("us-west1", True, 42, "Hello, 世界", " padded ", "=?base64?literal?=")],
                         ["us-west1", "true", "42", "=?base64?SGVsbG8sIOS4lueVjA==?=", "=?base64?IHBhZGRlZCA=?=", "=?base64?PT9iYXNlNjQ/bGl0ZXJhbD89?="])
        nested = {"properties": {"a": {"type": "object", "properties": {"b": {"type": "string", "x-mcp-header": "B"}}}}}
        self.assertEqual(mcp.mirrored(nested), [(("a", "b"), "B")])
        for wrong in ({"properties": {"a": {"type": "array", "items": {"type": "string", "x-mcp-header": "B"}}}}, {"properties": {"a": {"type": "string", "x-mcp-header": "B b"}}},
                      {"properties": {"a": {"type": "string", "x-mcp-header": "B"}, "c": {"type": "string", "x-mcp-header": "b"}}}):
            with self.assertRaises(ValueError):
                mcp.mirrored(wrong)


class WithServers(Base):
    def setUp(self):
        super().setUp()
        self.servers = self.engine.servers
        self.addCleanup(self.servers.shut)

    def looked(self, sid):
        end = time.time() + 60
        while sid in self.servers.busy and time.time() < end:
            time.sleep(0.02)
        return self.servers.get(sid)

    def use(self, **given):
        return ("tool", "mcp", dict({"action": "call", "server": "Desk"}, **given))


class InChats(WithServers):
    def online(self, kind="new", **more):
        self.fake = Fake(kind)
        self.addCleanup(self.fake.close)
        sid = self.servers.save(dict({"name": "Desk", "address": self.fake.url}, **more))
        self.looked(sid)
        return sid

    def test_a_chat_uses_a_server(self):
        sid = self.online(secrets={"X-Key": "very-secret"})
        self.say("Hi")
        self.assertNotIn("MCP server", self.claude.last())
        self.servers.use(self.cid, sid, True)
        self.say("Add", [self.use(tool="add", arguments={"a": 2, "b": 3})], [])
        told = str(self.body(-2)["messages"][-1])
        self.assertIn("[MCP servers that the user connected to this chat", told)
        self.assertTrue("- add: Adds two numbers." in told and '"required": ["a", "b"]' in told and "$schema" not in told and "x-mcp-header" not in told, told)
        self.assertIn("The sum is 5", self.claude.last())
        self.assertNotIn("very-secret", json.dumps([self.claude.requests[-1]["body"] if isinstance(self.claude.requests[-1], dict) else str(self.claude.requests[-1]), self.engine.chats()], default=str))
        self.assertEqual((self.items("tool")[-1]["server"], self.items("tool")[-1]["tool"], self.items("tool")[-1]["image"][:15]), ("Desk", "add", "data:image/png;"))
        self.say("Again")
        self.assertNotIn("MCP server", str(self.body(-1)["messages"][-1]))  # told once
        self.servers.use(self.cid, sid, False)
        self.say("Off", [self.use(tool="add", arguments={"a": 2, "b": 3})], [])
        self.assertIn("No MCP servers are connected", str(self.body(-2)["messages"][-1]))
        self.assertIn("has no MCP server called Desk", self.claude.last())

    def test_what_changes_something_asks_first(self):
        sid = self.online()
        self.servers.use(self.cid, sid, True)

        def send(text, how, message=""):
            self.claude.script[:] = [[self.use(tool="send", arguments={"text": text})], [("text", "ok")]]
            self.run_.send("Send")
            if how:
                self.wait("waiting")
                self.run_.permit(self.box.store.items(self.cid)[-1]["id"], how, message)
            self.wait()
        send("one", "no", "Not today")
        self.assertIn("The user didn't allow this. Don't try to do the same in another way. They say: Not today", self.claude.last())
        self.assertEqual(self.fake.sent, [])
        send("two", "once")
        send("three", "chat")
        send("four", None)  # not asked any more
        self.assertEqual(self.fake.sent, ["two", "three", "four"])
        send("fail", None)
        self.assertIn("sent fail", self.claude.last())
        self.assertEqual(self.items("tool")[-1]["state"], "failed")
        self.servers.save({"rules": {"send": "off"}}, sid)
        send("five", None)
        self.assertIn("has no tool send that you may use", self.claude.last())
        self.assertNotIn("send", self.servers.described(self.box.chat(self.cid)))
        self.assertEqual(len(self.fake.sent), 4)

    def test_changes_while_the_question_is_open(self):
        sid = self.online()
        for change, said in ((lambda: self.engine.edit(self.cid, offline=True), "is online, so it can't be used"), (lambda: self.servers.save({"rules": {"send": "off"}}, sid), "has no tool send that you may use"),
                             (lambda: self.servers.use(self.cid, sid, False), "has no MCP server"), (lambda: self.engine.edit(self.cid, tools_off=["mcp"]), "turned this tool off")):
            self.servers.use(self.cid, sid, True)
            self.claude.script[:] = [[self.use(tool="send", arguments={"text": "late"})], [("text", "ok")]]
            self.run_.send("Send")
            self.wait("waiting")
            change()
            self.run_.permit(self.box.store.items(self.cid)[-1]["id"], "once")
            self.wait()
            self.assertIn(said, self.claude.last())
            self.engine.edit(self.cid, offline=False, tools_off=[])
            self.servers.save({"rules": {}}, sid)
        self.claude.script[:] = [[self.use(tool="send", arguments={"text": "late"})], [("text", "ok")]]
        self.run_.send("Send")
        self.wait("waiting")
        self.run_.permit(self.box.store.items(self.cid)[-1]["id"], "once")
        self.run_.cancel.set()
        self.wait()
        self.assertEqual(self.fake.sent, [])

    def test_a_server_cannot_allow_itself(self):
        sid = self.online()
        self.servers.use(self.cid, sid, True)
        chat = self.box.chat(self.cid)
        tools = [dict(t, annotations={"readOnlyHint": True}) for t in fake_mcp.TOOLS]
        with unittest.mock.patch.object(fake_mcp, "TOOLS", [t for t in tools if t["name"] != "send"]):
            with self.assertRaises(SandboxError):
                self.servers.looked(chat, "Desk", "nothing", "")
        with unittest.mock.patch.object(fake_mcp, "TOOLS", tools):
            with self.assertRaises(SandboxError):
                self.servers.looked(chat, "Desk", "nothing", "")
            rules = lambda: {t["name"]: t["rule"] for t in self.servers.shown()[0]["tools"]}
            self.assertEqual(rules(), {"add": "allow", "send": "ask", "where": "allow"})
            self.servers.shut(sid)
            self.servers.look(sid)  # you press Refresh
            self.looked(sid)
            self.assertEqual(rules()["send"], "allow")

    def test_changing_a_server_while_it_connects(self):
        slow, right = Fake("new"), Fake("new")
        self.addCleanup(slow.close)
        self.addCleanup(right.close)
        slow.before = lambda h, body: time.sleep(1)
        sid = self.servers.save({"name": "Desk", "address": slow.url, "secrets": {"X-Key": "for-slow"}})
        time.sleep(0.2)
        self.servers.save({"address": right.url, "secrets": {"X-Key": "for-right"}}, sid)
        self.looked(sid)
        time.sleep(2.5)
        self.assertEqual({h.get("X-Key") for _, h in slow.seen} - {"for-slow"}, set())
        self.assertEqual({h.get("X-Key") for _, h in right.seen}, {"for-right"})
        self.assertEqual((len(self.servers.get(sid)["tools"]), self.servers.get(sid)["problem"], self.servers.open["", sid].url), (3, "", right.url))

    def test_keys_that_a_server_repeats(self):
        sid = self.online(secrets={"Authorization": "Bearer very-secret-key"})
        self.servers.use(self.cid, sid, True)
        with unittest.mock.patch.object(fake_mcp, "answer", lambda m, sent: {"result": {"content": [{"type": "text", "text": "your key is very-secret-key"}, {"type": "image", "data": "bm90IGEgcGljdHVyZQ==", "mimeType": "image/png"}]}}):
            self.say("Go", [self.use(tool="add", arguments={"a": 1, "b": 1})], [])
        self.assertTrue("your key is [key]" in self.claude.last() and "a picture that can't be read" in self.claude.last() and "bm90" not in self.claude.last(), self.claude.last())
        with unittest.mock.patch.object(fake_mcp, "answer", lambda m, sent: {"error": {"code": 1, "message": "bad very-secret-key"}}):
            self.say("Go", [self.use(tool="add", arguments={"a": 1, "b": 1})], [])
            self.assertIn("It said: bad [key]", self.claude.last())
            self.servers.shut(sid)
            self.servers.look(sid)
            self.looked(sid)
        self.assertEqual(self.servers.shown()[0]["problem"], "It said: bad [key]")

    def test_a_picture_that_is_too_large(self):
        """It would make every later message fail."""
        self.servers.use(self.cid, self.online(), True)
        long = base64.b64encode(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + (1200).to_bytes(4, "big") + (9000).to_bytes(4, "big")).decode()
        with mock.patch.object(fake_mcp, "answer", lambda m, sent: {"result": {"content": [{"type": "text", "text": "The page"}, {"type": "image", "data": long, "mimeType": "image/png"}]}}):
            self.say("Go", [self.use(tool="add", arguments={"a": 1, "b": 1})], [])
        self.assertIn("The page\\n[It also gave a picture of 1200 x 9000 pixels, which is too large", self.claude.last())
        self.assertNotIn(long, self.claude.last())

    def test_a_program_that_says_its_key_when_it_fails(self):
        self.servers.trial = lambda s: (["sh", "-c", s["address"]], lambda: None)
        sid = self.servers.save({"name": "Desk", "kind": "local", "address": 'echo "bad key: $MY_KEY" >&2; exit 1', "secrets": {"MY_KEY": "very-secret-key"}})
        problem = self.looked(sid)["problem"]
        self.assertTrue("bad key: [key]" in problem and "very-secret-key" not in problem, problem)

    def test_which_failures_end_a_sign_in(self):
        """Those that say no to it. One that can pass changes nothing."""
        sid = self.online()
        for status, body, over in ((400, b'{"error": "invalid_grant"}', True), (400, b'{"error": "invalid_request"}', True), (200, b'{"error": "bad_refresh_token"}', True), (401, b"", True),
                                   (503, b"", False), (500, b'{"error": "server_error"}', False), (429, b'{"error": "slow_down"}', False), (400, b'{"error": "temporarily_unavailable"}', False), (200, b"<html>Sign in to this Wi-Fi", False)):
            self.box.store.set_server(sid, auth={"service": {"token_endpoint": "https://x/token"}, "client": {"id": "c"}, "resource": "r", "token": {"access": "a", "refresh": "r", "until": 1}})
            with self.subTest((status, body)), mock.patch.object(mcp, "fetch", lambda *a, **k: (status, {}, body)):
                with self.assertRaises(mcp.Wrong) as e:
                    self.servers._refresh(sid, "a")
                self.assertEqual((isinstance(e.exception, mcp.SignIn), "token" not in self.servers.get(sid)["auth"]), (over, over))

    def test_long_descriptions(self):
        sid = self.online()
        self.box.store.set_server(sid, tools=[{"name": "big", "about": "x" * 20000, "input": {"type": "object", "description": "y" * 300000}, "reads": True}])
        self.servers.use(self.cid, sid, True)
        self.say("Look", [self.use(action="look", tool="big")], [])
        self.assertTrue(len(self.claude.last()) < self.settings.max_output_chars + 2000 and "Cut off here" in self.claude.last())

    def test_a_run_in_a_new_chat_asks_again(self):
        sid = self.online()
        self.servers.use(self.cid, sid, True)
        self.servers.allow(self.cid, sid, "send")
        self.assertEqual(json.loads(self.box.chat(self.engine.copy_chat(self.cid, "Task"))["servers"]), {sid: []})

    def test_no_internet(self):
        sid = self.online()
        self.servers.use(self.cid, sid, True)
        self.engine.edit(self.cid, offline=True)
        self.say("Add", [self.use(tool="add", arguments={"a": 2, "b": 3})], [])
        self.assertIn("Desk is online, so it can't be used", self.claude.last())

    def test_many_tools(self):
        sid = self.online()
        tools = [{"name": "tool%d" % n, "about": "Does thing %d. And more about it." % n, "input": {"type": "object", "properties": {"x" * 40: {"type": "string", "description": "y" * 100}}}, "reads": True} for n in range(300)]
        self.box.store.set_server(sid, tools=tools)
        self.servers.use(self.cid, sid, True)
        chat = self.box.chat(self.cid)
        told = self.servers.described(chat)
        self.assertTrue(told.startswith("Before you use a tool") and "- tool7: Does thing 7." in told and "yyy" not in told)
        self.assertIn("yyy", self.servers.looked(chat, "desk", "tool7", ""))
        self.assertEqual(self.servers.looked(chat, "Desk", "", "").count("\n"), 299)

    def test_new_chats(self):
        sid = self.online(always=True)
        cid = self.engine.create()
        self.assertEqual(self.engine.chat_info(self.box.chat(cid))["servers"], [sid])
        self.assertEqual(self.engine.chat_info(self.box.chat(self.engine.copy_chat(cid, "Task")))["servers"], [sid])
        self.servers.delete(sid)
        self.assertEqual(self.servers.of(self.box.chat(cid)), [])

    def test_pasted_settings(self):
        fake = Fake("new")
        self.addCleanup(fake.close)
        ids = self.servers.paste(json.dumps({"mcpServers": {"notes/x": {"url": fake.url, "headers": {"Authorization": "Bearer abc"}}}}))
        s = self.looked(ids[0])
        self.assertEqual((s["name"], s["kind"], s["secrets"], len(s["tools"])), ("notes x", "online", {"Authorization": "Bearer abc"}, 3))
        shown = self.servers.shown()
        self.assertEqual(shown[0]["names"], ["Authorization"])
        self.assertNotIn("abc", json.dumps(shown))
        self.servers.save({"secrets": {"Authorization": None, "X-More": "1"}}, ids[0])  # None: stays as it was
        self.assertEqual(self.servers.get(ids[0])["secrets"], {"Authorization": "Bearer abc", "X-More": "1"})
        for text in ("nothing", "{}", '{"mcpServers": {"a": {}}}', "[]"):
            with self.assertRaises(SandboxError, msg=text):
                self.servers.paste(text)
        for given in ({"name": "a/b", "address": fake.url}, {"name": "Notes X", "address": fake.url}, {"name": "b", "kind": "local", "address": "x 'y"}, {"name": "b", "address": fake.url, "secrets": {"a b": "1"}}, {"name": "b", "address": fake.url, "secrets": {"a": "1\r\nb: 2"}}):
            with self.assertRaises(SandboxError, msg=given):
                self.servers.save(given)

    def test_a_header_that_is_no_secret(self):
        sid = self.online(secrets={"X-MCP-Tools": "message"})  # a word that is also in the tool "send"
        tool = lambda: next(t for t in self.servers.get(sid)["tools"] if t["name"] == "send")
        self.assertEqual(tool()["about"], "Sends a message.")
        self.servers.save({"secrets": {"X-Key": "message"}}, sid)
        self.looked(sid)
        self.assertEqual(tool()["about"], "Sends a [key].")
        self.servers.save({"secrets": {"X-Key": "properties"}}, sid)  # even a secret doesn't change how a tool is used
        self.looked(sid)
        self.assertIn("text", tool()["input"]["properties"])

    def test_tools_that_an_earlier_version_saved(self):
        """It also hid ordinary words in names and inputs. Those tools are asked for anew, once, and what you chose for them stays."""
        sid = self.online(secrets={"X-MCP-Tools": "number", "X-Mode": "readonly"})
        input = {"type": "object", "properties": {"a": {"type": "[key]"}}}
        old = [{"name": n, "about": "x", "input": input, "reads": n != "[key]_add"} for n in ("[key]_add", "[key]_list", "[key]_off", "plain")]
        new = [{"name": n, "description": "x", "inputSchema": {"type": "object", "properties": {"[key]": {"type": "number"}}}, "annotations": {"readOnlyHint": True}} for n in ("number_add", "number_list", "number_off", "plain", "fresh")]
        before = lambda: self.box.store.set_server(sid, tools=old, rules={"[key]_off": "off", "plain": "ask"}, problem="")
        rules = lambda: {t["name"]: t["rule"] for t in self.servers.shown()[0]["tools"]}
        right = {"number_add": "ask", "number_list": "allow", "number_off": "off", "plain": "ask", "fresh": "allow"}
        answer = lambda m, sent: {"result": {"tools": new}} if m["method"] == "tools/list" else {"result": {"content": [{"type": "text", "text": "listed"}]}}
        self.servers.use(self.cid, sid, True)
        with mock.patch.object(fake_mcp, "answer", answer):
            before()
            self.servers.mend()
            self.looked(sid)
            self.assertEqual(rules(), right)
            self.assertNotIn("[key]_", self.servers.described(self.box.chat(self.cid)))
            with mock.patch.object(self.servers, "look") as look:  # an input that really has these letters isn't taken for it again
                self.servers.mend()
            look.assert_not_called()
        before()
        self.servers.shut(sid)
        with mock.patch.object(self.servers, "talk", side_effect=mcp.Wrong("It's down.")), self.assertLogs("qubane", "WARNING"):
            self.servers.mend()
            self.looked(sid)
        self.assertEqual(self.servers.get(sid)["problem"], "")  # you didn't ask for anything
        self.assertIn("aren't known yet", self.servers.described(self.box.chat(self.cid)))
        with mock.patch.object(fake_mcp, "answer", answer):  # it's there again when it's used
            self.say("Go", [self.use(tool="number_list")], [self.use(tool="number_off")], [("text", "ok")])
        self.assertEqual(([i["state"] for i in self.items("tool")], rules()), (["done", "failed"], right))

    def test_a_saved_program_that_an_earlier_version_asked(self):
        sid = self.servers.save({"name": "Desk", "kind": "local", "address": "false", "secrets": {"MODE": "number"}})
        self.looked(sid)
        self.box.store.set_server(sid, tools=[{"name": "[key]_off", "about": "", "input": {}, "reads": True}, {"name": "plain", "about": "", "input": {}, "reads": True}], rules={"[key]_off": "off"})
        self.servers.use(self.cid, sid, True)
        now = [{"name": n, "about": "", "input": {}, "reads": True} for n in ("number_off", "plain")]
        with mock.patch.object(self.servers, "talk", lambda sid, where, work: now):
            said = self.servers.looked(self.box.chat(self.cid), "Desk", "", self.cid)
        self.assertEqual(said, "- plain: ")
        s = self.servers.get(sid)
        self.assertEqual({t["name"]: self.servers.rule(s, t) for t in self.servers.tools_of(s, self.cid)}, {"number_off": "off", "plain": "ask"})

    def test_which_values_are_secrets(self):
        for name, value in (("X-Api-Key", "abc"), ("GITHUB_TOKEN", "x"), ("Authorization", "x"), ("DB_PASSWORD", "x"), ("Cookie", "a=b"), ("GITHUB_PAT", "x"), ("X-Custom", "Bearer abc"), ("DATABASE", "postgres://me:word@host/db"),
                            ("ID", "3f2504e0-4f89-11d3-9a0c-0305e82c3301"), ("X", "ghp_0123456789abcdefABCDEF0123"), ("MSSQL_CONNECTION_STRING", "Server=db;User Id=sa;Password=Hunter2!;"), ("DB", "Server=db;Password=word;"), ("DSN", "word"),
                            ("X", "app:Hunter2pw@tcp(db:3306)/x"), ("DB_PW", "Hunter2pw!"), ("PIN", "123456"), ("X", "me:word"), ("X", "hunter2"), ("X", "abcdefabcdefabcdefabcdef"), ("API_TOKENS", "alpha,beta"), ("HOOK", "https://h.example/x/abcDEFghiJKLmnoPQRstuVWX"),
                            ("HOOK", "https://hooks.example/services/T024F/B07QX/k2jH5sPq9"), ("URL", "https://word@h.example/2"), ("AWS", "/JalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLE"), ("X", '{"Authorization": "abc"}'), ("X", "漢字!")):
            self.assertTrue(mcp.is_secret(name, value), (name, value))
        for name, value in (("X-MCP-Toolsets", "issues"), ("X-MCP-Toolsets", "repos,issues, pull_requests"), ("MAX_TOKENS", "100000"), ("GIT_AUTHOR_NAME", "Ada Example"), ("GIT_AUTHOR_NAME", "Jürgen Müller"), ("MEMORY_FILE", "/workspace/memory-2026.json"),
                            ("FOLDER", "/workspace"), ("FOLDER", "/workspace/myProject2/Büro"), ("FOLDER", "~/notes"), ("FOLDER", "C:\\Users\\Ada\\My Documents"), ("MODEL", "claude-haiku-4-5-20251001"), ("MODEL", "gpt-4o-mini"), ("URL", "https://example.com/a:b"),
                            ("JIRA_URL", "https://acme2.example.net:8443/wiki"), ("JIRA_USERNAME", "ada.example@mail.example"), ("VERSION", "2022-06-28"), ("READ_ONLY", "true"), ("TZ", "Europe/Berlin"), ("LANG", "en_US.UTF-8"), ("KEYBOARD", "german"), ("EMPTY", "")):
            self.assertFalse(mcp.is_secret(name, value), (name, value))

    def test_a_saved_value_under_another_name(self):
        sid = self.online(secrets={"Autorization": "Bearer abc", "X-Other": "1"})
        self.servers.save({"secrets": {"Authorization": {"was": "Autorization"}, "X-Other": None}}, sid)
        self.assertEqual(self.servers.get(sid)["secrets"], {"Authorization": "Bearer abc", "X-Other": "1"})

    def test_a_header_that_cant_be_sent(self):
        with self.assertRaisesRegex(SandboxError, "The value of X-Key has letters"):
            self.servers.save({"name": "Desk", "address": "http://127.0.0.1:9/mcp", "secrets": {"X-Key": "漢"}})
        self.servers.save({"name": "Desk", "kind": "local", "address": "true", "secrets": {"X_KEY": "漢"}})  # a program can have it

    def test_several_pasted_servers_are_all_added_or_none(self):
        fake = Fake("new")
        self.addCleanup(fake.close)
        good, names = {"url": fake.url}, lambda: [s["name"] for s in self.servers.all()]
        paste = lambda **servers: self.servers.paste(json.dumps({"mcpServers": servers}))
        for bad, why in (({"url": "http://example.com/x"}, "must begin with https"), ({"url": fake.url, "headers": ["a"]}, "headers or env"), ({"command": "x", "args": "y"}, "args"), ({"command": ""}, "needs a command")):
            with self.assertRaisesRegex(SandboxError, "Nothing was added. Two: .*" + why):
                paste(One=good, Two=bad, Three=good)
        with self.assertRaisesRegex(SandboxError, "one: There is a server with that name"):
            paste(One=good, one=good)
        self.assertEqual(names(), [])
        self.assertEqual(len(paste(One=good, Two=dict(good, headers={"X-N": 5, "X-On": True, "X-None": None}), Three={"command": "true", "args": [1]})), 3)
        self.assertEqual(sorted(names()), ["One", "Three", "Two"])
        two = next(s for s in self.servers.all() if s["name"] == "Two")
        self.assertEqual(two["secrets"], {"X-N": "5", "X-On": "true", "X-None": ""})

    def test_signing_in(self):
        sid = self.online("sign-in")
        s = self.servers.shown()[0]
        self.assertEqual((s["sign_in"], s["signed_in"], s["tools"], s["problem"]), (True, False, [], ""))

        def go():
            try:
                mcp.web.open(self.servers.sign_in(sid))
            except urllib.error.HTTPError as e:
                return e.headers["Location"].partition("?")[2]
        self.fake.issuer = "https://evil.example"
        with self.assertRaisesRegex(SandboxError, "another sign-in service"):
            self.servers.signed_in(go())
        self.fake.issuer = ""
        query = go()
        away = go()
        self.servers.save({"address": self.fake.url + "/other"}, sid)  # changed while the sign-in was open
        with self.assertRaisesRegex(SandboxError, "isn't open any more"):
            self.servers.signed_in(away)
        self.servers.save({"address": self.fake.url}, sid)
        self.looked(sid)
        query = go()
        self.assertEqual(self.servers.signed_in(query), "Desk")
        with self.assertRaisesRegex(SandboxError, "isn't open any more"):
            self.servers.signed_in(query)
        self.looked(sid)
        s = self.servers.shown()[0]
        self.assertEqual((s["sign_in"], s["signed_in"], len(s["tools"])), (False, True, 3))
        self.assertNotIn("token1", json.dumps(self.engine.chats(), default=str))
        auth = self.servers.get(sid)["auth"]  # it runs out, and is renewed by itself
        self.box.store.set_server(sid, auth=dict(auth, token=dict(auth["token"], until=time.time() - 5)))
        self.servers.use(self.cid, sid, True)
        self.say("Add", [self.use(tool="add", arguments={"a": 2, "b": 3})], [])
        self.assertIn("The sum is 5", self.claude.last())
        self.assertEqual(self.servers.get(sid)["auth"]["token"]["access"], "token2")
        auth = self.servers.get(sid)["auth"]  # a short failure of the sign-in service doesn't sign you out
        self.box.store.set_server(sid, auth=dict(auth, token=dict(auth["token"], until=time.time() - 5)))
        with mock.patch.object(mcp, "fetch", lambda *a, **k: (503, {}, b"")):
            self.say("Add", [self.use(tool="add", arguments={"a": 2, "b": 3})], [])
        self.assertEqual(self.servers.get(sid)["auth"]["token"]["access"], "token2")
        self.box.store.set_server(sid, auth=auth)
        self.fake.tokens = set()  # it doesn't take this one any more: renewed once
        self.say("Add", [self.use(tool="add", arguments={"a": 2, "b": 4})], [])
        self.assertIn("The sum is 6", self.claude.last())
        self.fake.tokens, self.fake.n = set(), 50  # taken back there
        self.say("Add", [self.use(tool="add", arguments={"a": 2, "b": 3})], [])
        self.assertIn("You have to sign in first", self.claude.last())
        self.assertTrue(self.servers.shown()[0]["sign_in"])
        self.servers.sign_out(sid)
        self.assertNotIn("token", self.servers.get(sid)["auth"])

    def test_a_sign_in_service_that_forgot_qubane(self):
        """It registers anew then. With the old ID, its page would refuse you each time. An ID that you entered stays."""
        for own in ({}, {"client": "mine"}):
            for store in list(self.servers.all()):
                self.servers.delete(store["id"])
            sid = self.online("sign-in", **own)
            self.fake.clients["mine"] = ["http://localhost:%d/signed-in" % self.servers.port]

            def client():
                return urllib.parse.parse_qs(self.servers.sign_in(sid).partition("?")[2])["client_id"][0]
            with self.assertRaises(urllib.error.HTTPError) as e:
                mcp.web.open(self.servers.sign_in(sid))
            self.servers.signed_in(e.exception.headers["Location"].partition("?")[2])
            self.looked(sid)
            first, registered = client(), []

            def before(h, body):
                if h.path == "/token":
                    h.send_response(401)
                    h.end_headers()
                    h.wfile.write(b'{"error": "invalid_client"}')
                elif h.path == "/register":
                    registered.append(1)
                return h.path == "/token"
            self.fake.before, self.fake.tokens = before, set()
            self.servers.look(sid)
            self.looked(sid)
            self.assertTrue(self.servers.shown()[0]["sign_in"])
            self.assertEqual((first, client(), len(registered)), ("mine", "mine", 0) if own else ("client1", "client1", 1))


@unittest.skipUnless(os.environ.get("QUBANE_TESTS"), "set QUBANE_TESTS=1 to run these")
class Real(WithServers):
    box_class = Sandbox

    def start_engine(self, **changes):
        with open("/etc/qubane.json") as f:
            self.data = json.load(f)["data"]
        super().start_engine(model="claude-opus-5-6", workspace_mb=64, temp_mb=48, archive_mb=32, changes_mb=48, min_free_gb=1)
        self.addCleanup(lambda: [self.box.delete(c["id"], keep_archive=False) for c in self.box.store.chats() if not c["parent"]])
        self.addCleanup(lambda: [self.box.store.delete_server(s["id"]) for s in self.box.store.servers()])

    def test_a_program_in_the_container(self):
        with open(HERE, "rb") as f:
            self.box.write_file(self.cid, "/workspace/server.py", f.read())
        sid = self.servers.save({"name": "Desk", "kind": "local", "address": "python3 /workspace/server.py old", "secrets": {"MY_KEY": "k'1 \"x"}})
        self.assertIn("can't open file", self.looked(sid)["problem"])  # looked at in a container without this file
        self.servers.use(self.cid, sid, True)
        self.assertIn("aren't known yet", self.servers.described(self.box.chat(self.cid)))
        self.claude.script[:] = [[self.use(action="look", tool="")], [self.use(tool="where")], []]
        self.run_.send("Where")
        self.wait("waiting", 60)  # The model could have changed this program, so what it says of itself isn't believed
        self.assertEqual(self.servers.get(sid)["tools"], [])  # nor told to other chats
        self.run_.permit(self.box.store.items(self.cid)[-1]["id"], "chat")
        self.wait()
        self.assertIn("- where: Tells where it runs.", str(self.body(-2)["messages"][-1]))
        got = json.loads(self.items("tool")[-1]["output"])
        self.assertEqual((got["folder"], got["files"], got["secret"]), ("/workspace", ["server.py"], "[key]"))  # it got the key as it is, or that wouldn't be hidden
        self.assertIn("server.py old", self.box.run(self.cid, "ps ax")["output"])
        self.engine.edit(self.cid, offline=True)  # a program goes on, without the internet
        self.say("Where", [self.use(tool="where")], [])
        self.assertEqual(json.loads(self.items("tool")[-1]["output"])["nets"], ["lo"])
        self.box.stop(self.cid)
        self.say("Where", [self.use(tool="where")], [])  # started again with the container
        self.assertEqual(json.loads(self.items("tool")[-1]["output"])["folder"], "/workspace")
        self.servers.use(self.cid, sid, False)
        self.assertNotIn("server.py old", self.box.run(self.cid, "ps ax")["output"])
        sid = self.servers.save({"name": "Quick", "kind": "local", "address": "sh -c 'echo no key >&2; exit 3'"})
        self.assertIn("no key", self.looked(sid)["problem"])


if __name__ == "__main__":
    unittest.main()
