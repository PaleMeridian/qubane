"""Grok with a subscription: signing in, renewing, every way xAI can say no, and a chat."""

import http.client
import json
import os
import threading
import time
from unittest import mock

from qubane import grok
from qubane.links import Links
from qubane.llm import ModelError
from qubane.settings import Settings
from tests import test_chat
from tests.fake_xai import ENDED, NOT_COVERED, USED_UP, FakeXai

RED = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="


class OnThePage(test_chat.Web):
    """Only what is new here. Web's own tests run in test_chat."""

    def setUp(self):
        self.xai = FakeXai()
        self.addCleanup(self.xai.close)
        patch = mock.patch.multiple(grok.Grok, issuer=self.xai.url, resource=self.xai.url + "/v1")
        patch.start()
        self.addCleanup(patch.stop)
        super().setUp()
        self.link = self.app.links.all["grok"]

    def row(self):
        return next(link for link in self.ask("GET", "/api/state")[1]["links"] if link["id"] == "grok")

    def go(self, *answers):
        """Sign in. Returns what the page shows when it's over."""
        self.xai.answers = list(answers)
        url = self.ask("POST", "/api/links/grok/sign-in", {})[1]["url"]
        end = time.time() + 15
        while (self.row().get("signing") or {}).get("step") == "waiting" and time.time() < end:
            time.sleep(0.02)
        self.assertLess(time.time(), end)
        return url, self.row()

    def say_to(self, text, *script, model="grok:grok-4.7"):
        self.xai.script[:] = script
        self.engine.edit(self.cid, model=model)
        self.run_.send(text)
        self.wait()

    def test_signing_in(self):
        url = self.ask("POST", "/api/links/grok/sign-in", {})[1]["url"]
        self.xai.answers = ["authorization_pending"] * 1000
        self.assertEqual(url, self.xai.url + "/device?user_code=ABCD-1234")
        self.assertEqual(self.row()["signing"], {"step": "waiting", "url": url, "code": "ABCD-1234"})
        self.assertEqual(self.ask("DELETE", "/api/links/grok/sign-in")[0], 200)
        self.assertIsNone(self.row()["signing"])
        with mock.patch.object(grok.time, "sleep", lambda s, real=time.sleep: real(min(s, 0.02))):
            row = self.go("authorization_pending", "slow_down", "authorization_pending")[1]
        self.assertEqual((row["connected"], row["account"], row["problem"], row["models"]), (True, "me@example.com", "", 4))
        self.assertIn("grok:grok-4.7", [m["id"] for m in self.app.links.models()])
        state = json.dumps(self.ask("GET", "/api/state")[1])
        self.assertNotIn("refresh1", state)
        self.assertEqual(oct(os.stat(self.data + "/grok.json").st_mode & 0o777), "0o600")
        self.assertEqual(self.xai.agents, {"Qubane"})
        self.assertTrue(Links(Settings(self.data)).all["grok"].connected())
        self.assertEqual(self.ask("DELETE", "/api/links/grok")[1]["said"], "")
        self.assertEqual((self.row()["connected"], self.xai.forms[-1][0], self.xai.forms[-1][1]["token"]), (False, "/oauth2/revoke", "refresh1"))

    def held(self):
        """Sign in up to the small question that shows whether the plan can be used. Returns what lets it go on, and its thread."""
        real, there, go, who = self.link.ask, threading.Event(), threading.Event(), []

        def ask(*args, **options):
            who.append(threading.current_thread())
            there.set()
            go.wait(10)
            return real(*args, **options)
        patch = mock.patch.object(self.link, "ask", ask)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(go.set)
        self.link.sign_in()
        self.assertTrue(there.wait(5))
        return go, who[0]

    def test_cancelling_at_the_last_moment(self):
        go, thread = self.held()
        self.assertEqual(self.ask("DELETE", "/api/links/grok/sign-in")[0], 200)
        told = []
        with mock.patch.object(self.link, "on_change", lambda: told.append(self.link.connected())):
            go.set()
            thread.join(5)
        self.assertEqual((self.row()["connected"], self.row()["models"], self.row()["signing"]), (False, 0, None))
        self.assertEqual((self.xai.forms[-1][0], told), ("/oauth2/revoke", [False]))  # and the page hears of it

    def test_beginning_again_at_the_last_moment(self):
        go, thread = self.held()
        self.xai.answers = ["authorization_pending"] * 1000
        self.link.sign_in()
        go.set()
        thread.join(5)
        self.assertEqual((self.row()["connected"], (self.row()["signing"] or {}).get("step")), (False, "waiting"))
        self.link.cancel()

    def test_an_answer_that_breaks_off(self):
        self.go()
        self.link._save(until=0)
        broken = mock.Mock(status=200, read=mock.Mock(side_effect=http.client.IncompleteRead(b'{"acc')))
        with mock.patch("qubane.openai.ask", lambda *a, **k: (mock.Mock(), broken)), self.assertRaises(ModelError) as e:
            self.link.token()
        self.assertEqual((e.exception.kind, self.link.connected()), ("connection", True))

    def test_not_allowed_or_too_late(self):
        for answer, said in (("access_denied", "didn't allow it"), ("expired_token", "no longer valid"), ("something_odd", "something_odd")):
            row = self.go(answer)[1]
            self.assertEqual((row["connected"], row["signing"]["step"]), (False, "failed"))
            self.assertIn(said, row["signing"]["problem"])
        self.xai.close()
        url, row = self.go()
        self.assertIsNone(url)
        self.assertIn("couldn't be started", row["signing"]["problem"])
        self.xai = FakeXai()  # so that it can be closed again

    def test_a_plan_that_is_not_covered(self):
        """Whether xAI says so when signing in, for the list of models, or by listing none. Then nothing is left behind."""
        for answers, refuse, models in ((["permission_denied"], None, None), ([], (403, NOT_COVERED), None), ([], None, [])):
            self.xai.refuse = refuse
            if models is not None:
                self.xai.models = models
            row = self.go(*answers)[1]
            self.assertEqual((row["connected"], row["models"], row["signing"]["step"]), (False, 0, "failed"))
            self.assertIn("doesn't let this account's plan be used in other apps", row["signing"]["problem"])
            self.assertIn("https://api.x.ai/v1", row["signing"]["problem"])
            self.assertNotIn("refresh_token", self.link.have)

    def test_a_plan_that_is_used_up(self):
        """That can pass, so the sign-in stays."""
        real = self.link.ask

        def ask(*args, **options):
            self.xai.refuse = (403, USED_UP)
            return real(*args, **options)
        with mock.patch.object(self.link, "ask", ask):
            row = self.go()[1]
        self.assertEqual((row["connected"], row["models"]), (True, 4))
        self.assertIn("nothing is left", row["problem"])
        self.say_to("Hi")
        self.assertIn("nothing is left", self.items("error")[-1]["text"])
        self.xai.refuse = None
        self.say_to("Hi", [("failed", {"message": USED_UP["error"], "code": None})])  # it can also come in the middle
        self.assertIn("nothing is left", self.items("error")[-1]["text"])
        self.say_to("Hi", [("text", "Hello")])
        end = time.time() + 5
        while self.row()["problem"] and time.time() < end:  # it works again, and the page says so
            time.sleep(0.02)
        self.assertEqual(self.row()["problem"], "")

    def test_a_chat(self):
        self.go()
        self.box.read_file = lambda cid, path: __import__("base64").b64decode(RED)
        self.say_to("Look", [("think", "I should look."), ("tool", "read", {"path": "/workspace/a.png"})], [("text", "It's red.")])
        self.assertEqual([k for k, _ in self.kinds()], ["user", "reasoning", "tool", "text"])
        second = self.xai.requests[1]
        self.assertIn("secret I should look.", json.dumps(second["input"]))  # its reasoning goes back to it
        kinds = [i["type"] for i in second["input"]]
        self.assertEqual(kinds[-2:], ["function_call_output", "message"])  # the picture, right behind the result
        self.assertIn(RED, json.dumps(second["input"][-1]))
        self.assertEqual((second["store"], second["prompt_cache_key"], second["reasoning"]["effort"]), (False, "qubane-" + self.cid, "high"))
        self.assertEqual(self.engine.chat_info(self.box.chat(self.cid))["cost"], 0)
        self.say_to("And now?", [("text", "I can't see it.")], model="grok:grok-4.20-0309-reasoning")
        self.assertNotIn(RED, json.dumps(self.xai.requests[-1]["input"]))
        self.assertIn("can't see pictures", json.dumps(self.xai.requests[-1]["input"]))

    def test_tokens_are_renewed(self):
        self.go()
        self.assertEqual(self.xai.count, 1)
        self.xai.good = {"another"}  # it ended before its time: xAI says that with a 403
        self.say_to("Hi", [("text", "Hello")])
        self.assertEqual((self.xai.count, self.items("error")), (2, []))
        self.assertEqual(self.link.have["refresh_token"], "refresh2")  # the one before works no more
        self.xai.life = 900
        self.link._save(until=0)
        self.say_to("Hi", [("text", "Hello")])
        self.assertTrue(500 < self.link.have["until"] - time.time() <= 900, self.link.have["until"])  # what stands in the token counts
        self.xai.good, self.xai.count = set(), 50
        self.say_to("Hi", [("text", "Hello")])
        self.assertIn("sign-in is over", self.items("error")[-1]["text"])
        self.assertFalse(self.row()["connected"])

    def test_words_of_xai(self):
        self.go()
        for status, body, kind, said in ((403, ENDED, "authentication_error", "sign-in is over"), (403, {"code": "x", "error": "Content violates usage guidelines."}, "permission_error", "Content violates"),
                                         (400, {"code": "x", "error": "Invalid PNG image."}, "invalid_request_error", "Invalid PNG image."), (429, {"code": "x", "error": "Too many requests"}, "rate_limit_error", "Too many requests")):
            e = self.link.wrong({"code": body["code"], "message": body["error"]}, status)
            self.assertEqual(e.kind, kind)
            self.assertIn(said, self.link.explain(e))
        busy = mock.Mock(status=429, headers={"retry-after": "7"}, read=lambda *most: b'{"code": "x", "error": "Too many requests"}')
        self.assertEqual(self.link._error(busy).after, 7)

    def test_usage(self):
        self.assertEqual(self.ask("GET", "/api/usage")[1]["plans"][1:], [])
        self.go()
        plan = self.ask("GET", "/api/usage")[1]["plans"][-1]
        self.assertEqual((plan["name"], plan["windows"]["seven_day"]["utilization"], plan["windows"]["seven_day"]["resets_at"]), ("Grok", 0.125, 1798970400))
        self.xai.billing = {"used": {"val": 250}, "monthlyLimit": {"val": 1000}, "billingPeriodEnd": "nonsense"}
        self.assertEqual(self.link.usage()["windows"]["month"]["utilization"], 0.25)
        self.xai.billing = {}
        self.assertIn("doesn't tell", self.ask("GET", "/api/usage")[1]["plans"][-1]["problem"])

    def test_rules_of_tools(self):
        given = {"type": "object", "required": ["format"], "properties": {"format": {"type": "string", "format": "uri"}, "pattern": {"type": "array", "items": {"type": "string", "pattern": "^a"}}, "kind": {"enum": ["pattern"]}}}
        self.assertEqual(grok.plain(given), {"type": "object", "required": ["format"], "properties": {"format": {"type": "string"}, "pattern": {"type": "array", "items": {"type": "string"}}, "kind": {"enum": ["pattern"]}}})
        self.go()
        self.assertEqual([(m["id"], m["name"], m.get("efforts"), m.get("context")) for m in self.link.models()], [
            ("grok-4.7", "Grok 4.7", ["low", "medium", "high"], 256000), ("grok-4.3", "Grok 4.3", ["low", "high"], 256000), ("grok-4.20-0309-reasoning", "Grok 4.20 0309 Reasoning", None, 256000), ("grok-build-0.1", "Grok Build 0.1", None, 256000)])


for name in dir(test_chat.Web):  # those that Web has itself, not again
    if name.startswith("test_"):
        setattr(OnThePage, name, None)
