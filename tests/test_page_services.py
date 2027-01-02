"""Connecting services on the real page, and what chats with them say. Like test_page.py, this needs Playwright and a Chrome."""

import json
import re
import unittest

from tests import test_page
from tests.fake_compatible import FakeCompatible
from tests.fake_openai import FakeOpenAI

setUpModule = test_page.setUpModule


class Services(test_page.Page):
    def setUp(self):
        super().setUp()
        self.others = FakeCompatible()
        self.addCleanup(self.others.close)

    def connections(self):
        self.page.get_by_role("button", name="Settings", exact=True).click()
        self.page.locator("dialog button.nav", has_text="Connections").click()

    def one(self, name):
        return self.page.locator(".connection", has=self.page.locator("strong", has_text=re.compile("^%s$" % re.escape(name))))

    def begin(self, url, name="", kind=None):
        """Fill in what a new service is. Returns the window."""
        self.one("Another service").get_by_role("button", name="Add").click()
        box = self.page.locator("dialog[open]").last
        box.get_by_label("Address", exact=True).fill(url)
        box.get_by_label("Name").fill(name)
        if kind:
            box.get_by_label("Works like").select_option(kind)
        box.get_by_role("button", name="Connect").click()
        return box

    def add(self, name, kind="ollama"):
        """A service, and a new chat with its first model."""
        self.connections()
        self.begin(self.others.at(kind), name, "openai")
        self.one(name).wait_for()
        self.page.locator("dialog.settings button[aria-label=Close]").click()
        self.sid = next(k for k, link in self.app.links.all.items() if link.name == name)
        self.page.get_by_role("button", name="New chat").first.click()
        self.page.locator("#main.home, main.home").wait_for()

    def model(self, name):
        self.page.locator("button.model").click()
        self.page.get_by_label("Model", exact=True).select_option(self.sid + ":" + name)
        self.page.get_by_role("button", name="Done").click()

    def send(self, text):
        self.page.get_by_label("Message", exact=True).fill(text)
        self.page.keyboard.press("Enter")

    def test_adding_one_in_a_hurry(self):
        """With the address of a request, and without a look at what it works like."""
        self.connections()
        box = self.begin("%s/chat/completions" % self.others.at("vllm"), "Mine", kind="anthropic")
        box.locator(".problem", has_text='This service works like OpenAI. Choose that under "Works like".').wait_for()
        box.get_by_label("Works like").select_option("openai")
        box.get_by_role("button", name="Connect").click()
        self.one("Mine").locator(".hint", has_text="/vllm/v1, 2 models").wait_for()
        self.assertEqual(self.others.requests, [])  # nothing was asked of a model

    def test_a_wrong_address(self):
        self.connections()
        for path in ("/groq", "/ollama/api", ""):  # the last one answers with a web page
            box = self.begin(self.others.url + path, kind="openai")
            box.locator(".problem", has_text="There is no list of models at this address. Is it right?").wait_for()
            box.get_by_role("button", name="Close").click()

    def test_another_account_of_chatgpt(self):
        """You didn't allow the plan, and then signed in as somebody else. The page offers what the other tab names."""
        ai = FakeOpenAI(page=True)
        self.addCleanup(ai.close)
        link = self.app.links.all["chatgpt"]
        link.issuer, link.resource = ai.url, ai.url + "/v1"
        self.connections()

        def sign_in(button, account, choice):
            with self.page.expect_popup() as opened:
                self.one("ChatGPT").get_by_role("button", name=button).click()
            tab = opened.value
            tab.locator("select[name=account]").select_option(account)
            tab.get_by_role("button", name=choice, exact=True).click()
            tab.locator(".signed-in").wait_for()
            said = tab.locator(".signed-in").inner_text()
            tab.close()
            return said
        self.assertIn("may not use your ChatGPT plan", sign_in("Sign in", "me@example.com", "Allow, but without the plan"))
        self.one("ChatGPT").get_by_text("Last time: me@example.com").wait_for()
        self.assertIn('choose "Use another account"', sign_in("Sign in", "other@example.com", "Allow"))
        self.assertIn("You're signed in", sign_in("Use another account", "other@example.com", "Allow"))
        self.one("ChatGPT").get_by_text("other@example.com").wait_for()

    def test_removed_during_the_first_reply(self):
        self.add("Mine")
        self.model("qwen3.5:9b")
        self.send('A secret\n!text Well.\n!wait 2\n!tool shell {"command": "ls"}\n!next\n!text never')
        self.page.locator(".items", has_text="Well.").wait_for()
        self.connections()
        self.one("Mine").get_by_role("button", name="Edit").click()
        self.page.locator("dialog[open]").last.get_by_role("button", name="Remove").click()
        self.page.locator("dialog[open]", has_text="can't go on until you choose another model").get_by_role("button", name="Remove").click()
        self.one("Mine").wait_for(state="detached")
        self.page.locator("dialog.settings button[aria-label=Close]").click()
        self.page.locator(".items", has_text="The service of this model was removed. Choose another model.").wait_for()
        self.assertIn("qwen3.5:9b", self.page.locator("button.model").inner_text())
        self.assertNotIn("A secret", json.dumps([self.claude.requests, self.claude.titles]))
        self.page.locator("button.model").click()  # and that is how it goes on
        self.page.get_by_label("Model", exact=True).select_option("claude:claude-opus-5-6")
        self.page.get_by_role("button", name="Done").click()
        self.page.get_by_role("button", name="Try again").click()
        self.until(lambda: "A secret" in json.dumps(self.claude.requests))

    def test_a_model_without_tools(self):
        self.add("Mine")
        self.model("gemma3:4b")
        self.send("Hi")
        self.page.locator(".items", has_text="This model can't use tools, which Qubane needs. Choose another model.").wait_for()


if __name__ == "__main__":
    unittest.main()
