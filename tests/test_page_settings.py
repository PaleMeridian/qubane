"""The settings, tasks, skills, memory and MCP servers on the real page. See test_page.py."""

import json
import os
import unittest

from qubane.sandbox import SandboxError
from tests import fake_mcp, test_page
from tests.test_page import Page

setUpModule = test_page.setUpModule


class Settings(Page):
    def setUp(self):
        super().setUp()
        self.fake = None

    def window(self):
        """One more window of the same browser."""
        page = self.page.context.new_page()
        page.set_default_timeout(15000)
        page.goto("http://localhost:%d/#key=%s&chat=%s" % (self.app.port, self.app.key, self.cid))
        page.wait_for_selector(".composer")
        return page

    def settings_at(self, group, page=None):
        page = page or self.page
        if not page.locator("dialog.settings[open]").count():
            page.locator("#chats .nav", has_text="Settings").click()
        page.locator("dialog.settings[open] .tabs-side .nav", has_text=group).click()
        return page.locator("dialog.settings[open] .settings-page")

    def field(self, group, label, page=None, kind="input"):
        return self.settings_at(group, page).locator(".setting", has_text=label).locator(kind).first

    def says(self, text, page=None):
        (page or self.page).locator("#messages", has_text=text).wait_for()

    def top(self):
        """The dialog in front."""
        return self.page.locator("dialog[open]").last

    def row(self, label):
        return self.top().locator("label.row", has=self.page.locator("span", has_text=label)).first


class Windows(Settings):
    def test_two_windows_dont_undo_each_other(self):
        other = self.window()
        self.field("Tools", "Run commands")
        browser = self.field("Tools", "Use a browser", other)
        self.field("Tools", "Run commands").click()
        self.until(lambda: self.settings.tools_off == ["shell"])
        browser.click()
        self.until(lambda: set(self.settings.tools_off) == {"shell", "browser"})
        for page in (self.page, other):
            for name in ("Run commands", "Use a browser"):
                box = self.field("Tools", name, page)
                self.until(lambda: not box.is_checked())
        models = lambda page: self.settings_at("Subagents", page).locator(".models")
        for page, name in ((self.page, "claude:claude-sonnet-5-6"), (other, "claude:claude-opus-5-6")):
            models(page).locator("select").select_option(name)
        self.until(lambda: len(self.settings.agent_models) == 3)
        for page in (self.page, other):
            self.until(lambda: models(page).locator("li").count() == 3)

    def test_another_window_follows_and_what_you_type_stays(self):
        other = self.window()
        words, size = self.field("Conversation", "Your instructions", other, "textarea"), self.field("Conversation", "Context size", other)
        words.fill("Half a sen")
        self.field("Conversation", "Context size").fill("300000")
        self.page.keyboard.press("Tab")
        self.until(lambda: size.input_value() == "300000")
        self.assertEqual(words.input_value(), "Half a sen")
        words.press("Tab")
        self.until(lambda: self.settings.instructions == "Half a sen")
        mine = self.field("Conversation", "Your instructions", kind="textarea")
        self.until(lambda: mine.input_value() == "Half a sen")
        self.field("Appearance", "Theme", kind="select").select_option("dark")
        self.until(lambda: "dark" in other.locator("#theme").get_attribute("href"))
        self.assertEqual(self.field("Appearance", "Theme", other, "select").input_value(), "dark")

    def test_steps_are_grouped_in_every_window(self):
        self.say("Go", [("tool", "shell", {"command": "ls"}), ("tool", "shell", {"command": "pwd"})], [("text", "Done.")])
        other = self.window()
        self.field("Appearance", "Group steps").click()
        other.locator(".item.group").first.wait_for()

    def test_the_empty_chat_that_is_open_takes_over_what_is_set(self):
        self.page.locator("#chats .nav", has_text="New chat").click()
        self.page.locator(".composer", has_text="Opus").wait_for()
        self.field("Chat defaults", "Model", kind="select").select_option("claude:claude-sonnet-5-6")
        self.page.locator(".composer", has_text="Sonnet").wait_for()

    def test_a_chat_that_changes_while_it_opens(self):
        other, held = self.chat("Chat B"), []
        self.page.route("**/api/chats/" + other, lambda route: held.append((route, route.fetch())))
        self.go("Chat B")
        self.until(lambda: self.page.wait_for_timeout(10) or held)
        self.engine.edit(other, effort="max")
        self.until(lambda: self.page.evaluate("(id) => import('/ui.js').then((m) => m.app.state.chats.get(id).effort)", other) == "max")
        held[0][0].fulfill(response=held[0][1])
        self.shows("Chat B")
        self.assertIn("Max", self.page.locator(".composer").inner_text())

    def test_too_late_after_goes_back(self):
        late = self.field("Conversation", "Too late after")
        for wrong in ("", "-1", "1.5", "100001"):
            late.fill(wrong)
            late.press("Tab")
            self.assertEqual(late.input_value(), "1", wrong)
        late.fill("2")
        late.press("Tab")
        self.until(lambda: self.settings.late_seconds == 7200)


class Servers(Settings):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.engine.servers.shut)
        self.fake = fake_mcp.FakeMCP()
        self.addCleanup(self.fake.close)

    def server(self, way, **given):
        sid = self.engine.servers.save(dict({"name": "Desk", "address": self.fake.at(way)}, **given))
        self.until(lambda: not self.engine.servers.busy)
        return sid

    def open_server(self):
        self.settings_at("MCP servers").locator(".entry .about", has_text="Desk").click()

    def test_a_server_that_comes_while_you_look_at_other_settings(self):
        self.settings_at("Limits")
        self.page.evaluate("new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")
        self.server("mcp")
        self.settings_at("MCP servers").locator(".entry", has_text="23 tools").wait_for()

    def test_a_saved_header_gets_another_name(self):
        sid = self.server("key", secrets={"Autorization": "Bearer stand-in-key"})
        self.open_server()
        self.top().locator(".secret input").first.fill("Authorization")
        self.top().locator("button", has_text="Save").click()
        self.until(lambda: self.engine.servers.get(sid)["secrets"] == {"Authorization": "Bearer stand-in-key"})
        self.until(lambda: len(self.engine.servers.get(sid)["tools"]) > 5)

    def test_a_value_without_a_name(self):
        sid = self.server("mcp")
        self.open_server()
        self.top().locator("button", has_text="Add one").click()
        self.top().locator(".secret input").last.fill("lost")
        self.top().locator("button", has_text="Save").click()
        self.says("One of the values has no name.")
        self.assertEqual(self.engine.servers.get(sid)["secrets"], {})

    def test_more_access_is_not_a_missing_sign_in(self):
        sid = self.server("login/steps")
        self.app.engine.servers.signed_in(self.fake.allow(self.engine.servers.sign_in(sid)).partition("?")[2])
        self.until(lambda: self.engine.servers.get(sid)["tools"])
        with self.assertRaises(SandboxError):
            self.engine.servers.call(sid, next(t for t in self.engine.servers.get(sid)["tools"] if t["name"] == "write"), {"text": "x"}, "")
        self.settings_at("MCP servers").locator(".entry", has_text="needs more access. The rest works").wait_for()
        self.open_server()
        self.top().locator(".head", has_text="It wants more access than you allowed").wait_for()
        self.assertEqual(self.top().locator(".head button").all_inner_texts(), ["Sign in again", "Sign out", "Refresh"])

    def ask_first(self, tool, **given):
        """The model uses a tool of the server in the chat."""
        self.engine.servers.use(self.cid, self.sid, True)
        self.claude.script[:] = [[("tool", "mcp", {"action": "call", "server": "Desk", "tool": tool, "arguments": given})], [("text", "Used it.")]]
        self.run_.send("Use it")

    def test_all_pictures_of_a_tool(self):
        self.sid = self.server("mcp")
        self.ask_first("picture", count=3)
        self.page.locator(".item summary", has_text="picture").click()
        self.until(lambda: self.page.locator(".item .picture img").count() == 3)

    def test_a_question_with_a_long_name_in_it(self):
        self.page.set_viewport_size({"width": 420, "height": 860})
        self.sid = self.server("mcp")
        self.ask_first("write", text="a value with several words " * 5, a_very_long_argument_name_without_spaces="x")
        self.page.locator(".ask .given").wait_for()
        name, value, whole = (self.page.locator(".ask " + part).first.bounding_box()["width"] for part in (".given dt", ".given dd", ".given"))
        self.assertGreater(value, whole / 2)
        self.page.locator(".ask button", has_text="Don't allow").click()
        self.wait()


class Tasks(Settings):
    def new_task(self, kind):
        self.page.locator("#chats .nav", has_text="Scheduled").click()
        self.page.locator("dialog[open] button", has_text="New task").click()
        self.row("Name").locator("input").fill("Report")
        self.row("Message to").locator("textarea").fill("Write it")
        self.row("When").locator("select").first.select_option(kind)
        return self.top().locator(".row-under").first

    def schedule(self):
        self.top().locator("button", has_text="Schedule").click()

    def refused(self, field):
        self.schedule()
        self.assertTrue(field.evaluate("e => !e.validity.valid && document.activeElement === e"))
        self.assertEqual(self.engine.store.tasks(), [])

    def test_a_time_is_missing(self):
        for kind, field in (("days", "input[type=time]"), ("once", "input"), ("cron", "input"), ("every", "input")):
            with self.subTest(kind):
                when = self.new_task(kind)
                when.locator(field).fill("")
                self.refused(when.locator(field))
                self.page.reload()
                self.page.wait_for_selector(".composer")
        when = self.new_task("every")
        when.locator("select").select_option("1440")
        when.locator("input").fill("367")
        self.refused(when.locator("input"))
        when.locator("input").fill("366")
        self.schedule()
        self.until(lambda: [t["every"] for t in self.engine.store.tasks()] == [527040])

    def test_an_empty_field_that_is_hidden_again(self):
        self.new_task("every")
        rule = self.row("When Qubane wasn't running").locator("select")
        rule.select_option("skip")
        self.top().locator(".lateness input").fill("")
        rule.select_option("-1")
        self.schedule()
        self.until(lambda: [t["late"] for t in self.engine.store.tasks()] == [-1])

    def test_the_name_of_a_task_in_the_chat(self):
        self.page.locator(".composer").wait_for()
        self.claude.script[:] = [[("text", "Good morning.")]]
        self.run_.send("Report", task={"id": "abc123", "name": "Hourly report", "by": "you", "late": 0, "due": 0, "source": ""})
        self.wait()
        name = self.page.locator(".item.tool .what", has_text="Hourly report")
        name.wait_for()
        self.assertTrue(name.evaluate("e => e.scrollWidth <= e.clientWidth"))


class Texts(Settings):
    """Skills, memory and the key for the search."""

    def test_the_key_for_the_search(self):
        key = lambda: self.settings_at("Connections").locator("input[aria-label='Exa key']")
        button = lambda text: self.settings_at("Connections").locator("form button", has_text=text)
        key().scroll_into_view_if_needed()
        self.assertFalse(button("Remove").is_visible())
        key().fill("abc-123")
        key().press("Enter")
        self.says("Key saved.")
        self.assertEqual((self.settings.exa_key, key().input_value()), ("abc-123", ""))
        button("Save").click()
        self.assertEqual(self.settings.exa_key, "abc-123")
        key().fill("abc\u6f22")
        key().press("Enter")
        self.says("That isn't a key.")
        self.assertEqual(self.settings.exa_key, "abc-123")
        button("Remove").click()
        self.says("Key removed.")
        self.assertEqual(self.settings.exa_key, "")
        button("Remove").wait_for(state="hidden")

    def skill(self, name, text):
        folder = os.path.join(self.data, "skills", name)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write("---\nname: %s\ndescription: For tests\n---\n%s\n" % (name, text))

    def on_disk(self, name):
        with open(os.path.join(self.data, "skills", name, "SKILL.md"), encoding="utf-8") as f:
            return f.read()

    def test_skills_put_into_the_folder(self):
        self.skill("first", "One")
        self.settings_at("Skills").locator(".entry", has_text="first").wait_for()
        self.skill("second", "Two")
        self.page.evaluate("dispatchEvent(new Event('focus'))")  # you come back from the file manager
        self.settings_at("Skills").locator(".entry", has_text="second").wait_for()

    def test_a_skill_that_changed_on_disk(self):
        self.skill("report", "Old")
        self.settings_at("Skills").locator(".entry .about", has_text="report").click()
        words, save = self.page.locator("dialog.wide-dialog textarea").last, self.page.locator("dialog.wide-dialog button", has_text="Save")
        words.wait_for()
        self.skill("report", "From the disk")
        words.fill("From the page")
        save.click()
        asks = self.page.locator("dialog.small[open]", has_text="Save over it?")
        asks.locator("button", has_text="Cancel").click()
        self.assertIn("From the disk", self.on_disk("report"))
        save.click()
        asks.locator("button", has_text="Save").click()
        self.until(lambda: "From the page" in self.on_disk("report"))
        self.settings_at("Skills").locator(".entry .about", has_text="report").click()  # nothing else changed it, so it isn't asked
        words.fill("Once more")
        save.click()
        self.until(lambda: "Once more" in self.on_disk("report"))

    def test_the_length_of_a_memory(self):
        self.engine.buckets.make("Notes", most=300)
        self.engine.memory_changed()
        self.settings_at("Memory").locator(".entry .about", has_text="Notes").click()
        self.top().locator("textarea").fill("\U0001f642" * 200)
        self.top().locator("small", has_text="200 of 300 characters").wait_for()
        self.assertFalse(self.top().locator("small.careful").count())


if __name__ == "__main__":
    unittest.main()
