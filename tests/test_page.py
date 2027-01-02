"""The real page in a real browser, with a scripted model and no containers. It needs Playwright for Python and a Chrome or Chromium,
and is skipped without them."""

import contextlib
import hashlib
import io
import os
import re
import shutil
import threading
import time
import unittest
import zipfile
from unittest import mock

from qubane import browser as browsers
from qubane import preview, server
from qubane.links import Links
from qubane.sandbox import SandboxError
from tests import test_chat as chat

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
playwright = browser = None


def setUpModule():
    global playwright, browser
    if not sync_playwright:
        raise unittest.SkipTest("Playwright isn't installed")
    playwright = sync_playwright().start()
    unittest.addModuleCleanup(playwright.stop)
    names = [shutil.which(n) for n in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")] + [playwright.chromium.executable_path]
    path = next((p for p in names if p and os.path.exists(p)), None)
    if not path:
        raise unittest.SkipTest("There is no Chrome")
    browser = playwright.chromium.launch(executable_path=path, args=["--no-proxy-server"])
    unittest.addModuleCleanup(browser.close)


class Box(chat.NoContainer):
    def list_files(self, cid, archive=False, path=""):
        return {"entries": [[p.rpartition("/")[2], "file", 1] for p in sorted(self.files) if not archive and not path], "more": 0}

    def usage(self, cid):
        return {}


def packed(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in files.items():
            z.writestr(name, '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + text)
    return out.getvalue()


def office(main, kind, text, parts=()):
    """A Word or Excel file. parts: (path, kind, its text) of what the main part points to."""
    folder = main.partition("/")[0]
    link = lambda n, kind, to: '<Relationship Id="r%d" Type="%s" Target="%s"/>' % (n, TYPE + kind, to)
    links = lambda *all: '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">%s</Relationships>' % "".join(all)
    return packed({"[Content_Types].xml": '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                                          '<Default Extension="xml" ContentType="application/xml"/><Override PartName="/%s" ContentType="application/vnd.openxmlformats-officedocument.%s.main+xml"/></Types>' % (main, kind),
                   "_rels/.rels": links(link(1, "officeDocument", main)), main: text,
                   "%s/_rels/%s.rels" % (folder, main.partition("/")[2]): links(*(link(n + 1, kind, path) for n, (path, kind, _) in enumerate(parts))),
                   **{"%s/%s" % (folder, path): text for path, _, text in parts}})


def part(data, name):
    return zipfile.ZipFile(io.BytesIO(data)).read(name).decode()


class Page(chat.Base):
    box_class = Box

    def setUp(self):
        super().setUp()
        with mock.patch.object(server, "Links", lambda settings, box: Links(settings, claude=chat.Beside(settings, self.claude.url))):
            self.app = server.App(self.box)
        self.engine = self.app.engine
        http = server.Server(("127.0.0.1", 0), type("H", (server.Handler,), {"app": self.app}))
        self.app.port = http.server_address[1]
        self.enterContext(mock.patch.object(preview, "WEB_PORT", [self.app.port]))
        threading.Thread(target=http.serve_forever, daemon=True).start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        self.addCleanup(self.engine.close)
        self.cid = self.chat("Chat A")
        window = browser.new_context(viewport={"width": 1400, "height": 900}, accept_downloads=True)
        self.addCleanup(window.close)
        self.page = window.new_page()
        self.page.set_default_timeout(15000)
        self.page.goto("http://localhost:%d/#key=%s&chat=%s" % (self.app.port, self.app.key, self.cid))
        self.page.wait_for_selector(".composer")

    def chat(self, title, *script):
        """A chat that has begun."""
        self.cid = self.engine.create()
        self.say("Hello", *script)
        self.engine.edit(self.cid, title=title)
        return self.cid

    def works(self, cid):
        """The chat begins to work, and goes on until it's stopped."""
        self.claude.script[:] = [[("text", "At work."), ("wait", 60)]]
        run = self.engine.run(cid)
        run.send("Work")
        self.until(lambda: any(i["data"].get("text") == "At work." for i in self.engine.snapshot(cid)["items"]))
        return run

    @contextlib.contextmanager
    def held(self, on, name):
        """Whoever calls this waits, until the block ends."""
        real, free = getattr(on, name), threading.Event()

        def slow(*args, **options):
            free.wait(30)
            return real(*args, **options)
        with mock.patch.object(on, name, slow):
            try:
                yield
            finally:
                free.set()

    def go(self, title):
        self.page.locator("#chats .open", has_text=title).click()

    def shows(self, title):
        self.page.locator(".top .title", has_text=title).wait_for()

    # -- files in the panel

    def open(self, name, data=None):
        """Open a file from the list of files, as you would. data: put it there first."""
        if data is not None:
            self.box.files["/workspace/" + name] = data
        if not self.page.locator("#side").is_visible():
            self.page.locator(".top button[aria-label='Show files']").click()
        elif not self.page.locator("#side button[title='/workspace/%s']" % name).count():
            self.page.locator("button[aria-label='Close files']").click()
            self.page.locator(".top button[aria-label='Show files']").click()
        self.page.locator("#side button[title='/workspace/%s']" % name).click()

    def edit(self):
        self.page.locator(".pane.front button[aria-label=Edit]").click()

    def saved(self, name, before):
        """What is in the file, once it isn't that any more."""
        self.until(lambda: self.box.files["/workspace/" + name] != before)
        return self.box.files["/workspace/" + name]

    def close(self):
        self.page.locator("#view button[aria-label='Close the panel']").click()
        self.page.locator("#view").wait_for(state="hidden")

    def cursor(self, where, at):
        """Put the cursor into the first text of an element of the document. at: from its end when it's below 0."""
        self.page.locator(".pane.front .doc " + where).evaluate("""(n, at) => { const t = document.createTreeWalker(n, 4).nextNode(), s = getSelection();
            document.querySelector(".pane.front .doc").focus(); s.collapse(t, at < 0 ? t.length + at + 1 : at); }""", at)

    def word(self, text):
        """Type into the first paragraph of the Word document that is open."""
        self.edit()
        frame = self.page.locator(".pane.front iframe").element_handle().content_frame()
        self.until(lambda: frame.evaluate("typeof editing !== 'undefined' && editing && paras().length"))
        frame.evaluate("page.focus(); place(paras()[0], 1)")
        self.page.keyboard.type(text)
        self.page.locator(".pane.front button", has_text="Done").click()


class Watched(browsers.Browser):
    """A browser that only remembers what you did. Some of it takes a while."""

    def __init__(self):
        self.human, self.blocked, self.closed, self.where, self.cid = True, False, False, "", ""
        self.changed, self.version, self.writing, self.film = threading.Condition(), 0, threading.Lock(), threading.RLock()
        self.viewers, self.frame, self.casting, self.did, self.slow, self.fixed = 0, None, None, [], 0.3, False
        self.size, self.view, self.downloads = (800, 600), None, {}
        self.active = browsers.Tab("one", "")
        self.tabs = [self.active]

    alive = lambda self: not self.closed
    fit = _cast = let_go = close = lambda self, *args, **options: None

    def do(self, events):
        for e in events:
            if e["t"] == "text":
                time.sleep(self.slow)
            if not self.human:
                raise browsers.Trouble("Take control first.")
            self.did.append(e.get("text") if e["t"] == "text" else e.get("key", "") + ("^" if e.get("up") else ""))
        return {}

    def release(self):
        self.did.append("back")
        self.human = False
        self.touch()


class LiveView(Page):
    def test_what_you_did_last_comes_before_giving_back(self):
        b = Watched()
        self.engine.browsers.running[self.cid], self.engine.open_browser = b, lambda cid: None
        self.engine.changed(self.cid)
        self.page.locator("#main button[aria-label='You have control of the browser']").click()
        keys, back = self.page.locator(".browser .keys"), self.page.get_by_role("button", name="Give it back to")

        def types():
            keys.wait_for()
            keys.focus()
            for text in "\u6f22\u5b57":
                self.page.keyboard.insert_text(text)
            self.page.keyboard.press("Enter")
            back.click()
            self.page.get_by_role("button", name="Take control").wait_for()
        types()
        self.assertEqual([d for d in b.did if d], ["\u6f22", "\u5b57", "Enter", "Enter^", "back"])
        self.assertEqual(self.page.locator(".browser .stage .status").first.inner_text(), "")
        b.did, b.slow, b.human = [], 8, True  # one that hangs doesn't hold it up
        b.touch()
        back.wait_for()
        began = time.time()
        types()
        self.assertLess(time.time() - began, 7)
        self.assertEqual(b.did, ["back"])
        self.page.get_by_text("Some of what you did last didn't get through.").wait_for()


class Information(Page):
    def test_a_disk_that_is_to_grow(self):
        disk = {"used_mb": 40, "total_mb": 41, "grows": True}
        with mock.patch.object(Box, "usage", lambda box, cid: {"workspace": disk, "temp": dict(disk, grows=False)}):
            self.page.locator(".top button[aria-label='Chat information']").click()
            self.page.locator(".pop .disk", has_text="Workspace").get_by_text("larger size when the container starts again").wait_for()
        self.assertEqual(self.page.get_by_text("larger size when").count(), 1)


    def test_all_that_the_model_is_told(self):
        self.engine.edit(self.cid, persistent=True)
        self.say("Hello")
        self.page.locator(".top button[aria-label='Chat information']").click()
        self.page.get_by_text("View system prompt").click()
        told = self.page.locator(".told")
        told.locator("summary", has_text="Start subagents").click()
        self.assertIn("files", told.inner_text())
        for text in "You are talking with the user in Qubane", "Persistent mode is on now", "For the title of a new chat", "When the chat is summarized":
            self.assertIn(text, told.inner_text())


class Choices(Page):
    def test_thinking_can_be_off_where_the_service_lists_it(self):
        links = self.engine.links
        name, own = links.models()[0]["id"].split(":", 1)
        self.page.locator(".bar .model").click()
        levels = lambda: self.page.locator("select[aria-label=Effort] option").all_inner_texts()
        self.assertNotIn("Off", levels())
        self.page.keyboard.press("Escape")
        links.keep(name, [{"id": own, "name": "One", "efforts": ["none", "low", "max"]}])
        links.on_change()
        self.page.wait_for_timeout(300)
        self.page.locator(".bar .model").click()
        self.assertEqual(levels(), ["Off", "Low", "Max"])
        self.page.locator("select[aria-label=Effort]").select_option("none")
        self.until(lambda: self.engine.chat_info(self.box.store.chat(self.cid))["effort"] == "none")

    def test_a_newer_model(self):
        self.settings.save({"replaced": "Opus 5.5 isn't offered any more. Opus 5.6 took its place in Settings."})
        self.page.reload()
        self.page.locator(".composer").wait_for()
        self.page.get_by_role("button", name="New chat").first.click()
        box = self.page.locator("dialog[open]", has_text="Opus 5.6 took its place")
        box.get_by_role("button", name="OK").click()
        box.wait_for(state="detached")
        self.assertEqual(self.settings.replaced, "")

    def test_the_order_of_the_connections(self):
        self.page.locator("button", has_text="Settings").last.click()
        self.page.locator(".tabs-side button", has_text="Connections").click()
        seen = [t for t in self.page.locator(".library > h4, .connection strong").all_inner_texts() if t not in ("Claude Code", "Antigravity")]  # those need Docker
        self.assertEqual(seen, ["Sign in with an account", "ChatGPT", "Grok", "Use a key", "OpenAI API", "Anthropic API", "Another service"])

    def test_who_writes_the_titles(self):
        self.page.locator("button", has_text="Settings").last.click()
        self.page.locator(".tabs-side button", has_text="Conversation").click()
        choice = self.page.get_by_label("Model for chat titles")
        self.assertEqual(choice.locator("option").first.inner_text(), "Same as the chat")
        choice.select_option("none")
        self.until(lambda: self.settings.title_model == "none")


class Documents(Page):
    def numbered(self, more=""):
        """A Word file with lists, some of which begin to count anew."""
        level = '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="%s"/><w:lvlText w:val="%%1."/><w:lvlJc w:val="left"/></w:lvl>'
        kind = lambda n, look: '<w:abstractNum w:abstractNumId="%d"><w:multiLevelType w:val="hybridMultilevel"/>%s</w:abstractNum>' % (n, level % look)
        again = '<w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/></w:lvlOverride>'
        numbers = "".join('<w:num w:numId="%d"><w:abstractNumId w:val="%d"/>%s</w:num>' % n for n in ((1, 0, ""), (2, 90001 if more else 0, again), (3, 90002 if more else 1, again)))
        kinds = kind(0, "decimal") + kind(1, "upperRoman") + (kind(90001, "decimal") + kind(90002, "upperRoman")) * (2 if more else 0)
        paras = "".join('<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="%d"/></w:numPr></w:pPr><w:r><w:t>%s</w:t></w:r></w:p>' % p for p in ((1, "one"), (2, "two"), (3, "three")))
        return office("word/document.xml", "wordprocessingml.document", "<w:document %s><w:body>%s</w:body></w:document>" % (W, paras), [("numbering.xml", "numbering", "<w:numbering %s>%s%s</w:numbering>" % (W, kinds, numbers))])

    def test_word_changes_only_what_you_typed(self):
        for name, data in (("lists.docx", self.numbered()), ("damaged.docx", self.numbered("the definitions that earlier versions added"))):
            with self.subTest(name):
                first = part(data, "word/numbering.xml")
                for n in range(3):
                    self.open(name, data)
                    self.word("X")
                    data = self.saved(name, data)
                    self.assertIn("o" + "X" * (n + 1) + "ne", part(data, "word/document.xml"))
                    self.assertEqual(part(data, "word/numbering.xml"), first)
                    self.close()

    def test_closing_a_document_while_it_is_saved(self):
        """The file has the change already, but the page hasn't heard so yet."""
        real, free = self.engine.write_file, threading.Event()

        def late(*args, **options):
            out = real(*args, **options)
            free.wait(15)
            return out
        data = self.numbered()
        with mock.patch.object(self.engine, "write_file", late):
            self.open("closing.docx", data)
            self.word("X")
            self.saved("closing.docx", data)
            self.page.locator("#view button[aria-label='Close the panel']").click()
            self.page.wait_for_timeout(300)  # it would be gone by now, if it didn't wait
            with self.page.expect_response(lambda r: r.url.endswith("/save")):
                free.set()
            self.page.locator("#view").wait_for(state="hidden")
        self.page.wait_for_timeout(300)
        self.assertEqual(self.page.locator("dialog[open]").count(), 0)

    def told(self, text):
        """A short message at the top. It goes at once, or it would be in front of the tabs for a while."""
        self.page.locator("#messages", has_text=text).wait_for()
        self.page.evaluate("document.getElementById('messages').replaceChildren()")

    def unsaved(self, name, text=b"# Plan\n\nalpha\n"):
        """A document you're editing, and then its file goes away."""
        self.open(name, text)
        self.edit()
        self.cursor("p", -1)
        del self.box.files["/workspace/" + name]
        self.page.keyboard.type(" and mine")
        self.told("The file was renamed, moved or deleted.")

    def downloaded(self, button):
        with self.page.expect_download() as download:
            button.click()
        with open(download.value.path(), "rb") as f:
            return f.read()

    def test_what_cannot_be_saved_is_not_thrown_away(self):
        want, page = b"# Plan\n\nalpha and mine\n", self.page
        more = lambda what: page.locator(".pane.front button[aria-label=More]").click() or page.locator(".pop button", has_text=what)
        dialog, doc = page.locator("dialog[open]"), page.locator(".pane.front .doc", has_text="and mine")
        choose = lambda what: dialog.locator("button", has_text=what)
        self.unsaved("plan.md")
        for leave in (lambda: more("Show the Markdown").click(), lambda: page.locator(".pane.front button", has_text="Done").click(), lambda: page.locator("#view .tab .close").click(),
                      lambda: page.locator("#view button[aria-label='Close the panel']").click()):
            leave()
            dialog.locator("p", has_text="plan.md could not be saved: The file was renamed").wait_for()
            choose("Keep it open").click()
            dialog.wait_for(state="detached")
            doc.wait_for()
        self.assertEqual(self.downloaded(more("Download")), want)
        page.locator("#view .tab .close").click()
        self.assertEqual(self.downloaded(choose("Download")), want)
        page.locator("#view").wait_for(state="hidden")
        self.unsaved("other.md")
        self.chat("Chat B")
        self.go("Chat B")  # the tabs of this chat close with it
        self.assertEqual(self.downloaded(choose("Download")), want)
        self.assertNotIn("/workspace/plan.md", self.box.files)

    def test_throwing_away_what_cannot_be_saved(self):
        self.unsaved("plan.md")
        self.page.locator(".pane.front button", has_text="Done").click()
        self.page.locator("dialog[open] button", has_text="Throw them away").click()
        self.page.locator(".pane.front button[aria-label=Edit]").wait_for()
        self.assertEqual(self.page.locator(".pane.front .doc p").inner_text(), "alpha")
        self.close()  # and nothing asks any more

    def test_a_cell_that_cannot_be_saved_is_downloaded(self):
        data = office("xl/workbook.xml", "spreadsheetml.sheet", '<workbook %s><sheets><sheet name="S" sheetId="1" r:id="r1"/></sheets></workbook>' % S,
                      [("worksheets/sheet1.xml", "worksheet", "<worksheet %s><sheetData><row><c><v>1</v></c></row></sheetData></worksheet>" % S)])
        self.open("a.xlsx", data)
        self.edit()
        del self.box.files["/workspace/a.xlsx"]
        self.page.locator(".pane.front td[data-r='0'][data-c='0']").click()
        self.page.keyboard.type("77")
        self.page.keyboard.press("Enter")
        self.told("renamed, moved or deleted")
        self.page.locator("#view .tab .close").click()
        self.assertIn("<v>77</v>", part(self.downloaded(self.page.locator("dialog[open] button", has_text="Download")), "xl/worksheets/sheet1.xml"))
        self.page.locator("#view").wait_for(state="hidden")

    def shared(self, name, data, level="write"):
        """Open a document in a shared folder."""
        self.box.store.add_folder(self.cid, "docs", "linux", self.data, level)
        self.engine.changed(self.cid)
        self.until(lambda: self.page.evaluate("import('/ui.js').then((m) => m.app.info().folders[0]?.level)") == level)
        self.box.files["/shared/docs/" + name] = data
        self.page.evaluate("import('/viewer.js').then((m) => { m.openFile('/shared/docs/%s'); })" % name)

    def test_a_folder_that_becomes_read_only_ends_the_editing(self):
        for name, typed in (("a.md", ""), ("b.md", " mine")):
            with self.subTest(name):
                self.box.store.delete_folder(self.cid, "docs")
                self.shared(name, b"alpha\n")
                self.edit()
                self.page.locator(".pane.front .doc[contenteditable=true]").wait_for()
                self.box.store.set_level(self.cid, "docs", "read")
                self.cursor("p", -1)
                self.page.keyboard.type(typed)
                self.engine.changed(self.cid)
                self.told("Its folder is read-only in this chat now" if typed else "a.md can only be read now")
                self.page.locator(".pane.front button", has_text="Done").wait_for(state="detached")
                self.assertFalse(self.page.locator(".pane.front button[aria-label=Edit]").count())
                self.assertEqual(self.page.locator(".pane.front .doc").inner_text().strip(), "alpha" + typed)
                self.assertEqual(self.box.files["/shared/docs/" + name], b"alpha\n")
        self.page.locator("#view .tab", has_text="b.md").locator(".close").click()
        self.assertEqual(self.downloaded(self.page.locator("dialog[open] button", has_text="Download")), b"alpha mine\n")
        self.box.store.set_level(self.cid, "docs", "write")
        self.engine.changed(self.cid)
        self.edit()  # a.md can be edited again

    def test_a_document_follows_what_happens_elsewhere(self):
        shows = lambda text: self.page.locator(".pane.front .doc", has_text=text).wait_for()
        self.shared("a.md", b"one\n", "review")
        shows("one")
        self.engine.write_file(self.cid, "/shared/docs/a.md", b"from another window\n", hashlib.sha256(b"one\n").hexdigest())
        shows("from another window")
        with mock.patch.object(self.box, "review_finish", lambda *a: self.box.files.update({"/shared/docs/a.md": b"taken back\n"}) or {}), mock.patch.object(self.box.reviews, "_load", lambda *a: (None, {"changes": []})):
            self.engine.finish_review(self.cid, "docs", "0" * 16, [], False)
        shows("taken back")
        self.box.files["/shared/docs/a.md"] = b"by another program\n"
        look = "dispatchEvent(new Event('focus'))"
        with self.page.expect_response("**/file") as answer:  # a container isn't started for that
            self.page.evaluate(look)
        self.assertEqual(answer.value.status, 409)
        with mock.patch.object(self.box, "_status", lambda cid: "running"):
            self.page.evaluate(look)
            shows("by another program")
        self.edit()  # your own save doesn't read the file again
        self.cursor("p", -1)
        read = []
        with mock.patch.object(self.engine, "read_file", lambda *a: read.append(a) or self.box.read_file(*a)):
            self.page.keyboard.type("!")
            self.until(lambda: self.box.files["/shared/docs/a.md"] == b"by another program!\n")
            self.page.locator(".pane.front .saved", has_text="Saved").wait_for()
            self.page.evaluate("fetch('/api/state').then(() => new Promise((done) => setTimeout(done)))")
        self.assertEqual(len(read), 1)

    def test_a_change_that_cannot_be_applied_can_be_discarded(self):
        self.shared("a.md", b"one\n", "review")
        change = lambda n, path, **more: dict({"id": n, "path": path, "what": "new", "now": None, "problem": None, "conflict": False}, **more)
        changes = [change(0, "evil", what="link", problem="This link leads out of the folder."), change(1, "gone.txt", conflict=True), change(2, "old", what="deleted", now=["folder", "x", 1], folder=True, files=1)]
        asked = []
        with mock.patch.object(self.box, "review", lambda *a: {"token": "0" * 16, "git": 0, "cut": False, "changes": changes}), \
                mock.patch.object(self.box, "review_difference", lambda *a: {"note": "x"}), mock.patch.object(self.engine, "finish_review", lambda cid, name, token, ids, apply: asked.append((sorted(ids), apply)) or {}):
            self.page.evaluate("import('/panel.js').then((m) => { m.review({ name: 'docs', path: '/docs' }); })")
            pane, button = self.page.locator(".pane.front"), lambda name: self.page.locator(".pane.front .change-bar button", has_text=name)
            pane.locator(".change", has_text="gone.txt").locator(".careful", has_text="You deleted this after").wait_for()
            self.assertEqual(pane.locator(".change .kind").all_inner_texts(), ["link", "new", "deleted, 1 file"])
            self.assertEqual(pane.locator(".change input").evaluate_all("(l) => l.map((n) => n.checked)"), [False, False, True])
            pane.locator("input[aria-label=All]").click()
            button("Apply 2").click()
            self.until(lambda: asked == [([1, 2], True)])
            button("Discard 1").wait_for()  # read again
            pane.locator(".change", has_text="evil").locator("input").check()
            button("Discard 2").click()
            self.page.locator("dialog[open] button", has_text="Discard them").click()
            self.until(lambda: asked[1:] == [([0, 2], False)])

    def test_a_formula_with_a_brace_goes_to_word_and_back(self):
        self.open("sum.md", b"Before $\\underbrace{a+b}_{c}$ after\n")
        self.page.locator(".pane.front button[aria-label=More]").click()
        with self.page.expect_download() as download:
            self.page.locator(".pop button", has_text="Save as Word").click()
        with open(download.value.path(), "rb") as f:
            self.open("sum.docx", f.read())
        self.page.locator(".pane.front iframe").content_frame.locator("p", has_text="Before").wait_for()
        self.assertFalse(self.page.locator(".pane.front .problem").count())

    def test_settings_at_the_top_stay_out_of_word(self):
        self.open("front.md", b"---\ntitle: Letter\n---\n\n# Dear all\n")
        self.page.locator(".pane.front button[aria-label=More]").click()
        text = part(self.downloaded(self.page.locator(".pop button", has_text="Save as Word")), "word/document.xml")
        self.assertIn("Dear all", text)
        self.assertNotIn("Letter", text)

    def test_notes_are_counted_once(self):
        note = lambda n: '<w:r><w:rPr><w:vertAlign w:val="superscript"/></w:rPr><w:footnoteReference w:id="%d"/></w:r>' % n
        paras = "".join("<w:p><w:r><w:t>Line</w:t></w:r>%s</w:p>" % note(n) for n in (1, 2))
        notes = "".join('<w:footnote w:id="%d"><w:p><w:r><w:t>Note %d</w:t></w:r></w:p></w:footnote>' % (n, n) for n in (1, 2))
        data = office("word/document.xml", "wordprocessingml.document", "<w:document %s><w:body>%s</w:body></w:document>" % (W, paras), [("footnotes.xml", "footnotes", "<w:footnotes %s>%s</w:footnotes>" % (W, notes))])
        self.open("notes.docx", data)
        frame = self.page.locator(".pane.front iframe").content_frame
        frame.locator("p", has_text="Note 2").first.wait_for()
        self.assertEqual((frame.locator("sup").all_inner_texts(), frame.locator("li").all_inner_texts()), (["1", "2"], ["Note 1", "Note 2"]))
        self.word("X")
        self.assertEqual(part(self.saved("notes.docx", data), "word/document.xml").count('vertAlign w:val="superscript"'), 2)

    def test_what_a_viewer_says(self):
        pane = self.page.locator(".pane.front")
        with self.subTest("bars"):
            self.open("many.csv", b"name,n\n" + b"".join(b"r%d,%d\n" % (n, n) for n in range(1500)))
            pane.locator("select").first.select_option("bar")
            pane.locator(".plot .hint", has_text="Only the first 200 of 1,500 rows").wait_for(timeout=5000)
            pane.locator("select").first.select_option("line")
            self.assertFalse(pane.locator(".plot .hint").count())
        with self.subTest("picture"):
            self.open("broken.png", b"\x89PNG\r\n\x1a\nxx")
            pane.locator(".problem", has_text="isn't a picture").wait_for(timeout=5000)
        with self.subTest("long"):
            self.open("long.md", b"Some *text*.\n\n" * 30000)
            pane.locator(".hint", has_text="too long to show it formatted").wait_for(timeout=5000)
            self.assertFalse(pane.locator("button", has_text=re.compile("Rendered|Preview")).count())

    def test_a_lone_carriage_return(self):
        why = "line breaks in it that would be lost"
        odd = b"one\rmore\r\n\r\ntwo\n\nthree\n\nfour\n"
        self.open("old.md", odd)
        self.page.locator("#messages", has_text=why).wait_for()
        self.page.locator(".pane.front .doc", has_text="four").wait_for()
        self.assertFalse(self.page.locator(".pane.front button[aria-label=Edit]").count())
        self.page.reload()  # one that becomes such a file while it's open
        self.page.wait_for_selector(".composer")
        self.open("new.md", b"one\n\ntwo\n")
        self.page.locator(".pane.front button[aria-label=Edit]").wait_for()
        self.box.files["/workspace/new.md"] = odd
        self.page.locator("#view .tab .name").click()
        self.page.evaluate("import('/session.js').then((m) => m.fileMayDiffer('%s'))" % self.cid)
        self.page.locator(".pane.front .doc", has_text="four").wait_for()
        self.edit()
        self.page.locator("#messages", has_text=why).wait_for()
        self.assertEqual((self.box.files["/workspace/new.md"], self.box.files["/workspace/old.md"]), (odd, odd))

    def test_a_corrected_address_is_where_the_link_leads(self):
        text = b"It is at https://example.com/old-page now.\n\nRead [this][1] and [docs].\n\n[1]: https://example.com/guide\n[docs]: https://example.com/a_b\n"
        self.open("links.md", text)
        self.edit()
        self.cursor("p:nth-of-type(1) a", -1)
        for _ in "old-page":
            self.page.keyboard.press("Backspace")
        self.page.keyboard.type("new-page")
        self.cursor("p:nth-of-type(3) a:nth-of-type(1)", -1)
        self.page.keyboard.press("Backspace")
        self.page.locator(".pane.front button", has_text="Done").click()
        want = text.replace(b"old-page", b"new-page").replace(b"/guide", b"/guid")
        with contextlib.suppress(AssertionError):  # the next line says more
            self.until(lambda: self.box.files["/workspace/links.md"] == want, 5)
        self.assertEqual(self.box.files["/workspace/links.md"], want)

    def test_an_emptied_cell_leaves_the_others_where_they_are(self):
        row = lambda *cells: "<row>%s</row>" % "".join("<c><v>%d</v></c>" % c for c in cells)
        data = office("xl/workbook.xml", "spreadsheetml.sheet", '<workbook %s><sheets><sheet name="S" sheetId="1" r:id="r1"/></sheets></workbook>' % S,
                      [("worksheets/sheet1.xml", "worksheet", "<worksheet %s><sheetData>%s%s</sheetData></worksheet>" % (S, row(1, 2, 3, 4), row(10, 20)))])
        self.open("plain.xlsx", data)
        self.edit()
        self.page.locator(".pane.front td[data-r='0'][data-c='1']").click()
        self.page.keyboard.press("Delete")
        sheet = part(self.saved("plain.xlsx", data), "xl/worksheets/sheet1.xml")
        self.assertEqual(re.findall(r'<c r="(\w+)"><v>(\d+)</v>', sheet), [("A1", "1"), ("C1", "3"), ("D1", "4"), ("A2", "10"), ("B2", "20")])

    def test_a_late_preview_stays_away(self):
        self.chat("Chat P", [("text", "```html\n<p>This one takes long</p>\n```\n\n```csv\nname,number\nquick,1\nfox,2\n```")])
        self.go("Chat P")
        previews = self.page.locator("button.look", has_text="Preview")
        self.page.locator(".language", has_text="csv").wait_for()
        with self.page.expect_response("**/preview"):
            with self.held(self.app.previews, "page"):
                previews.nth(0).click()
                self.page.locator("#view .tab", has_text="Page").wait_for()
                previews.nth(1).click()
                self.page.locator(".pane.front td", has_text="quick").wait_for()
        self.page.evaluate("fetch('/api/state').then(() => new Promise((done) => setTimeout(done)))")  # what comes of the answer has happened after that
        self.assertTrue(self.page.locator(".pane.front td", has_text="quick").count())
        self.assertFalse(self.page.locator(".pane.front iframe").count())


class Chats(Page):
    def test_a_double_click_opens_a_dialog(self):
        for name in ("Settings", "Scheduled", "All chats"):
            self.page.locator("#chats .nav", has_text=name).first.dblclick()
            self.assertEqual(self.page.locator("dialog[open]").count(), 1, name)
            self.until(lambda: self.page.mouse.click(5, 5) or not self.page.locator("dialog[open]").count())  # beside it still closes it

    def test_a_message_you_change_while_you_change_another(self):
        a, b = self.cid, self.chat("Chat B")
        runs = []
        for cid, text in ((a, "waits in A"), (b, "waits in B")):
            runs.append(self.works(cid))
            runs[-1].send(text)
        held = lambda cid: [i["data"].get("held") for i in self.engine.snapshot(cid)["items"] if i["data"].get("state") == "waiting"]
        change = self.page.locator(".item.waits button[aria-label=Edit]")
        change.click()
        self.page.locator(".rewrite textarea:focus").fill("changed in A")
        self.go("Chat B")
        self.shows("Chat B")
        change.click()
        self.page.locator(".rewrite textarea:focus").fill("changed in B")
        self.page.locator(".rewrite button", has_text="Save").click()
        self.until(lambda: held(b) == [False])
        self.assertEqual(held(a), [True])
        self.go("Chat A")
        self.shows("Chat A")
        self.assertEqual(self.page.locator(".rewrite textarea").input_value(), "changed in A")
        self.page.locator(".rewrite button", has_text="Save").click()
        self.until(lambda: held(a) == [False])
        self.claude.script[:] = []
        for cid, run, text in zip((a, b), runs, ("changed in A", "changed in B")):
            run.send_now()
            self.cid = cid
            self.wait()
            self.assertIn(text, [i["data"].get("text") for i in self.engine.snapshot(cid)["items"] if i["kind"] == "user" and i["data"].get("state") != "waiting"])

    def test_tools_switched_off_quickly(self):
        names = [("shell", "Run commands"), ("read", "Read files"), ("write", "Write files")]
        self.page.locator("button.tools").click()
        with self.held(self.engine, "edit"):
            for _, label in names:
                self.page.locator(".pop label.switch", has_text=label).click()
        self.until(lambda: set(self.engine.snapshot(self.cid)["chat"]["tools_off"]) >= {n for n, _ in names})
        self.page.keyboard.press("Escape")
        self.page.locator("#chats .nav", has_text="Settings").click()
        self.page.locator(".tabs-side .nav", has_text="Tools").click()
        with self.held(self.settings, "save"):
            for _, label in names:
                self.page.locator(".settings-page label.setting", has_text=label).click()
        self.until(lambda: set(self.settings.tools_off) >= {n for n, _ in names})

    def test_buttons_are_for_the_chat_you_see(self):
        a, b = self.cid, self.chat("Chat B")
        runs = [self.works(a), self.works(b)]
        with self.held(self.engine, "snapshot"):
            self.go("Chat B")
            self.page.locator("#chats [aria-current=true]", has_text="Chat B").or_(self.page.locator("button.stop")).first.wait_for()
            self.page.locator("button.persistent").click()
            self.page.locator("button.stop").click()
            self.until(lambda: runs[0].state == "idle")
            self.assertNotEqual(runs[1].state, "idle")
            self.assertEqual([bool(self.engine.store.chat(c)["persistent"]) for c in (a, b)], [True, False])
            self.page.locator(".composer textarea").fill("written in A")
        self.shows("Chat B")
        self.assertEqual(self.page.locator(".composer textarea").input_value(), "")
        self.go("Chat A")
        self.shows("Chat A")
        self.assertEqual(self.page.locator(".composer textarea").input_value(), "written in A")

    def test_half_an_answer_stays(self):
        self.chat("Chat B")
        self.cid = a = next(c["id"] for c in self.engine.store.chats() if c["title"] == "Chat A")
        self.claude.script[:] = [[("tool", "ask_user", {"question": "Which one?", "choices": [{"label": "This"}, {"label": "That"}]})]]
        self.engine.run(a).send("Ask me")
        own = self.page.locator(".question input")
        own.fill("neither, because")
        self.go("Chat B")
        self.shows("Chat B")
        self.go("Chat A")
        self.shows("Chat A")
        self.assertEqual(own.input_value(), "neither, because")
        self.page.locator(".question button[aria-label=Answer]").click()
        self.wait()
        self.assertIn("neither, because", [i["data"].get("answer") for i in self.engine.snapshot(a)["items"]])

    def test_a_chat_deleted_in_another_window(self):
        run = self.run_
        self.box.store.delete_chat(self.cid)
        with self.assertRaisesRegex(SandboxError, "There is no chat"):
            run.send("Are you there?")


if __name__ == "__main__":
    unittest.main()
