"""The page in a chat: what hasn't been sent yet. It's built like test_page, and is skipped without a browser as well."""

import unittest

from unittest import mock

from qubane.sandbox import SandboxError
from tests import test_page as page

setUpModule = page.setUpModule


class MessageBar(page.Page):
    def test_a_long_text_beside_a_long_model_name(self):
        """It gets the whole width, and gives it back. With one short line everything is in one row."""
        box = self.page.locator(".composer textarea")
        wide = lambda: box.bounding_box()["width"] / self.page.locator(".composer .bar").bounding_box()["width"]
        self.page.locator(".bar .model").evaluate("b => b.firstChild.textContent = 'accounts/somebody/models/a-very-long-name-of-a-model-with-thinking (Another service)'")
        for size in (1400, 700):
            self.page.set_viewport_size({"width": size, "height": 800})
            box.fill("Hello")
            self.assertGreater(wide(), 0.25)
            self.assertLess(wide(), 0.9)
            box.fill("This is a test message. " * 20)
            self.assertGreater(wide(), 0.9)
            bar = self.page.locator(".composer .bar").bounding_box()
            rows = {round(b.bounding_box()["y"]) for b in self.page.locator(".bar > button:visible").all()}
            self.assertEqual(len(rows), 1)
            self.assertLessEqual(max(b.bounding_box()["x"] + b.bounding_box()["width"] for b in self.page.locator(".bar > button:visible").all()), bar["x"] + bar["width"])
            box.fill("")
            self.assertLess(wide(), 0.9)


class Limits(page.Page):
    def test_more_memory_for_one_chat(self):
        self.page.locator(".top button[aria-label='Chat information']").click()
        field = self.page.locator(".limit input").first
        self.assertRegex(field.get_attribute("placeholder"), r"^Auto: \d")
        field.fill("1.5")
        field.press("Enter")
        self.until(lambda: self.box.chat(self.cid)["memory_gb"] == 1.5)
        self.page.wait_for_timeout(400)  # it's drawn again, with what it is now
        self.assertEqual(self.page.locator(".limit input").first.input_value(), "1.5")
        self.page.locator(".limit input").first.fill("")
        self.page.locator(".limit input").first.press("Enter")
        self.until(lambda: self.box.chat(self.cid)["memory_gb"] == 0)

    def test_a_larger_workspace_and_32_bit_for_one_chat(self):
        self.box.set_bits32 = lambda cid, on: self.box.store.update(cid, bits32=int(on))
        self.page.locator(".top button[aria-label='Chat information']").click()
        field = self.page.get_by_label("Workspace (GB)")
        self.assertEqual(field.get_attribute("placeholder"), "Auto: %g" % round(self.settings.workspace_mb / 1024, 1))
        field.fill("30")
        field.press("Enter")
        self.until(lambda: self.box.chat(self.cid)["workspace_gb"] == 30)
        switch = self.page.get_by_role("switch", name="Allow 32-bit programs")
        for on in (True, False, True):
            switch.click()
            self.until(lambda: self.box.chat(self.cid)["bits32"] == on)
            self.page.wait_for_timeout(400)
            self.assertEqual((switch.is_checked(), field.input_value()), (on, "30"))
        with mock.patch.object(self.engine, "edit", side_effect=SandboxError("The model is working.")):
            switch.click()
            self.page.get_by_text("The model is working.").wait_for()
        self.assertTrue(switch.is_checked())  # refused, so it goes back


class Replies(page.Page):
    def test_a_blocked_message(self):
        self.say("My name is Ann.", [("text", "Half of it"), ("refuse", "cyber")])
        notice = self.page.locator(".item.notice", has_text="blocked this message (cyber)")
        notice.locator("button", has_text="Edit message").click()
        self.assertEqual(self.page.locator(".composer textarea").input_value(), "My name is Ann.")
        self.claude.script[:] = [[("text", "Fine")]]
        self.page.locator(".composer textarea").fill("Hello")
        self.page.keyboard.press("Enter")
        self.page.locator(".item.text", has_text="Fine").wait_for()
        self.assertFalse(notice.count())
        self.say("Once more", [("refuse", "")])
        self.say("Go on", [("text", "Well")])
        self.page.locator(".item.text", has_text="Well").wait_for()
        self.assertFalse(self.page.locator("button", has_text="Edit message").count())

    def test_a_message_between_two_steps(self):
        self.say("Look", [("think", "Hm."), ("update", "Found **it**."), ("tool", "shell", {"command": "ls"})], [("text", "Done")])
        self.page.locator(".item.text strong", has_text="it").wait_for()
        self.assertEqual(self.page.locator(".item.reasoning").count(), 1)


class Waiting(page.Page):
    def waits(self, *texts):
        """Messages that wait while the chat works."""
        run = self.works(self.cid)
        for text in texts:
            run.send(text)
        return run

    def users(self, state="waiting"):
        return [i["data"]["text"] for i in self.engine.snapshot(self.cid)["items"] if i["kind"] == "user" and i["data"].get("state") == state]

    def test_what_you_write_in_a_waiting_message_survives_a_reload(self):
        run = self.waits("later", "last")
        self.page.locator(".item.waits button[aria-label=Edit]").first.click()
        self.page.locator(".rewrite textarea:focus").fill("later, changed")
        self.page.reload()
        self.page.locator(".rewrite textarea").wait_for()
        self.assertEqual((self.page.locator(".rewrite textarea").input_value(), self.users()), ("later, changed", ["later", "last"]))
        self.assertEqual([i["data"].get("held") for i in self.engine.snapshot(self.cid)["items"] if i["data"].get("state") == "waiting"], [True, None])
        self.page.locator(".rewrite button", has_text="Save").click()
        self.until(lambda: self.users() == ["later, changed", "last"])
        self.page.locator(".rewrite").wait_for(state="detached")
        self.page.reload()
        self.page.locator(".item.waits", has_text="later, changed").wait_for()
        self.assertFalse(self.page.locator(".rewrite").count())
        run.stop()

    def test_a_waiting_message_that_is_gone_after_a_reload(self):
        run = self.waits("later")
        self.page.locator(".item.waits button[aria-label=Edit]").click()
        self.page.locator(".rewrite textarea:focus").fill("later, changed")
        self.page.goto("about:blank")
        n = next(i["id"] for i in self.engine.snapshot(self.cid)["items"] if i["data"].get("state") == "waiting")
        run.unsend(n)
        self.page.go_back()
        self.page.locator("#messages", has_text="What you wrote is in the message box").wait_for()
        self.assertEqual(self.page.locator(".composer textarea").input_value(), "later, changed")
        run.stop()

    def test_a_waiting_message_that_you_change_while_qubane_starts_again(self):
        """It lets go of all of them when it starts. The page takes this one again, or brings back what you wrote when it was sent."""
        run, box = self.waits("later"), self.page.locator(".composer textarea")
        held = lambda: [i["data"].get("held") for i in self.engine.snapshot(self.cid)["items"] if i["data"].get("state") == "waiting"]

        def start_again():
            run.revise(next(i["id"] for i in self.engine.snapshot(self.cid)["items"] if i["data"].get("state") == "waiting"), False)
            self.engine.bus.seq += 1  # the page misses something, so it loads everything again, as after a new start
            self.engine.changed(self.cid)
        self.page.locator(".item.waits button[aria-label=Edit]").click()
        self.page.locator(".rewrite textarea:focus").fill("later, changed")
        start_again()
        self.until(lambda: held() == [True])
        self.assertEqual(self.page.locator(".rewrite textarea").input_value(), "later, changed")
        self.page.locator(".rewrite button", has_text="Save").click()
        self.until(lambda: self.users() == ["later, changed"] and held() == [False])
        self.page.locator(".item.waits", has_text="later, changed").wait_for()
        self.assertEqual(box.input_value(), "")
        for text in "later, changed", "changed again":  # as it was, and with something new
            self.page.locator(".item.waits button[aria-label=Edit]").click()
            self.page.locator(".rewrite textarea:focus").fill(text)
            self.claude.script[:] = [[("text", "Next."), ("wait", 60)]]
            n = next(i["id"] for i in self.engine.snapshot(self.cid)["items"] if i["data"].get("state") == "waiting")
            run.revise(n, False)
            run.send_now()  # it's sent before the page can take it again
            self.page.locator(".rewrite").wait_for(state="detached")
            self.until(lambda: not self.users())
            self.assertEqual(box.input_value(), "" if text == "later, changed" else text)
            run.send("later, changed")
        self.page.locator("#messages", has_text="What you wrote is in the message box").wait_for()
        run.stop()

    def test_a_message_sent_while_another_is_on_its_way(self):
        box, texts = self.page.locator(".composer textarea"), ["first", "second", "third"]
        self.claude.script[:] = []

        def go():
            for text in texts:
                box.fill(text)
                box.press("Enter")
                self.assertEqual(box.input_value(), "")
            box.fill("not sent")
        said = lambda: [i["data"]["text"] for i in self.engine.snapshot(self.cid)["items"] if i["kind"] == "user"][1:]
        with self.held(self.app.engine, "run"):
            go()
        self.until(lambda: said() == texts)
        self.assertEqual(box.input_value(), "not sent")
        self.wait()
        asked = []
        self.page.route("**/send", lambda route: asked.append(route))
        go()
        self.until(lambda: self.page.evaluate("1") and asked)
        asked[0].abort()  # the first doesn't arrive, so none does: they come back in the same order
        self.until(lambda: box.input_value() == "first\n\nsecond\n\nthird\n\nnot sent")
        self.assertEqual(len(asked), 1)
        self.assertEqual(said(), texts)

    def test_the_bar_has_room(self):
        self.engine.links.keep("claude", [{"id": "claude-opus-5-6", "name": "Claude Opus 5.6 (Claude Code)"}])
        self.engine.edit(self.cid, model="claude-opus-5-6", persistent=True)
        self.works(self.cid)
        self.page.reload()
        self.page.locator("button.stop").wait_for()
        room = self.page.evaluate("""() => { const t = document.querySelector(".composer textarea"), s = getComputedStyle(t), c = document.createElement("canvas").getContext("2d");
            c.font = s.font; return t.clientWidth - parseFloat(s.paddingLeft) - parseFloat(s.paddingRight) - c.measureText(t.placeholder).width; }""")
        self.assertGreaterEqual(room, 0)  # what it says there isn't cut off
        self.page.locator(".composer textarea").fill("typed")
        self.page.set_viewport_size({"width": 420, "height": 800})
        rows = self.page.locator(".bar > button:visible").evaluate_all("(all) => [...new Set(all.map((b) => Math.round(b.getBoundingClientRect().bottom)))]")
        self.assertEqual((self.page.locator(".bar > button:visible").count(), len(rows)), (6, 1))


if __name__ == "__main__":
    unittest.main()
