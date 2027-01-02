"""Skills, memory buckets and scheduled tasks, with a scripted model and no containers."""

import base64
import hashlib
import io
import json
import os
import time
import unittest
import zipfile
from unittest import mock

from qubane import office, skills
from qubane.sandbox import SandboxError
from qubane.schedule import clock, cron, moment, next_cron
from tests.test_chat import Base

SKILL = "---\nname: weekly-report\ndescription: Writes the weekly report. Use it when asked for one.\n%s---\n\n# How\nRun scripts/make.py for $ARGUMENTS\n"


class Extras(Base):
    def setUp(self):
        super().setUp()
        self.skills, self.buckets, self.schedule = self.engine.skills, self.engine.buckets, self.engine.schedule

    def add(self, name="weekly-report", more=""):
        return self.skills.add({name + "/SKILL.md": ((SKILL % more).replace("weekly-report", name).encode(), False),
                                name + "/scripts/make.py": (b"#!/usr/bin/python3\nprint(1)\n", True)})

    def sent(self, n=-1):
        return "\n".join(b.get("text") or str(b.get("content")) for b in self.body(n)["messages"][-1]["content"])

    # -- skills

    def test_reading_the_top_of_a_skill(self):
        fields, body = skills.parse('---\nname: x\ndescription: >-\n  one\n  two\nlicense: MIT # yes\nallowed: "a: \\"b\\""\nother: \'it\'\'s\'\nmeta:\n  a: b\n---\nText\n---\nmore')
        self.assertEqual([(f[0], f[1]) for f in fields], [("name", "x"), ("description", "one two"), ("license", "MIT"), ("allowed", 'a: "b"'), ("other", "it's"), ("meta", "a: b")])
        self.assertEqual(body, "Text\n---\nmore")
        self.assertEqual(skills.parse("just text"), ([], "just text"))
        text = skills.compose("---\nname: x\ndescription: |\n  a\n  b\nmeta:\n  a: b\n---\nold", "y", 'say "hi": now', "new")
        self.assertEqual(text, '---\nname: y\ndescription: "say \\"hi\\": now"\nmeta:\n  a: b\n---\n\nnew\n')
        self.assertEqual(skills.parse(text)[0][1][1], 'say "hi": now')

    def test_claude_starts_a_skill(self):
        self.say("Hello")
        self.assertNotIn("skill", self.sent().lower())
        self.add()
        self.say("Report please", [("tool", "skill", {"action": "use", "name": "weekly-report"})], [("text", "ok")])
        self.assertIn(tools_note := "[Skills you can start with the tool skill, when one fits the task:\n- weekly-report: Writes the weekly report. Use it when asked for one.]", self.sent(1))
        self.assertIn("Run scripts/make.py", self.sent())
        self.assertIn("/skills/weekly-report, read-only: scripts/make.py", self.sent())
        self.assertTrue(os.access(os.path.join(self.skills.folder(self.cid), "weekly-report/scripts/make.py"), os.X_OK))
        self.say("Again")
        self.assertNotIn(tools_note, self.sent())  # said once
        self.skills.set_auto("weekly-report", "off")
        self.engine.skills_changed()
        self.assertEqual(os.listdir(self.skills.folder(self.cid)), [])
        self.say("Now", [("tool", "skill", {"action": "use", "name": "weekly-report"})], [])
        self.assertIn("There are no skills you can start now", self.sent(-2))
        self.assertIn("There is no skill weekly-report", self.sent())
        for a, b in zip(self.claude.requests, self.claude.requests[1:]):
            self.assertEqual((a["body"]["system"], a["body"]["tools"]), (b["body"]["system"], b["body"]["tools"]))

    def test_you_start_a_skill(self):
        self.add(more="disable-model-invocation: true\n")
        self.assertEqual(self.skills.get("weekly-report")["auto"], "you")
        self.say("/weekly-report week 52", [("tool", "skill", {"action": "use", "name": "weekly-report"})], [])
        first = self.sent(0)
        self.assertIn("The user started the skill weekly-report", first)
        self.assertIn("Run scripts/make.py for week 52", first)
        self.assertTrue(first.endswith("/weekly-report week 52"))
        self.assertNotIn("Skills you can start", first)
        self.assertEqual(self.items("user")[0]["skill"], "weekly-report")
        self.assertEqual(os.listdir(self.skills.folder(self.cid)), ["weekly-report"])
        self.say("/home/me is my folder")
        self.assertNotIn("started the skill", self.sent())
        other = self.engine.create()
        self.assertIsNone(self.engine.run(other).send("Go") or None)
        self.engine.edit(self.cid, tools_off=["skill"])
        self.say("/weekly-report")
        self.assertNotIn("Its instructions", self.sent())

    def test_adding_skills(self):
        z = io.BytesIO()
        with zipfile.ZipFile(z, "w") as f:
            f.writestr("My Skill/SKILL.md", "---\nname: My Skill\ndescription: d\n---\nDo it")
            f.writestr("My Skill/a/b.txt", "x")
            f.writestr("../../evil", "x")
            f.writestr("__MACOSX/My Skill/x", "x")
            f.writestr("second/skill.md", "---\ndescription: e\n---\nDo that")
        page = lambda name, data: skills.from_page([{"path": name, "data": base64.b64encode(data).decode()}])
        self.assertEqual(self.skills.add(page("x.zip", z.getvalue())), ["my-skill", "second"])
        self.assertEqual(self.skills.files("my-skill"), ["a/b.txt"])
        with self.assertRaises(skills.Exists):
            self.skills.add(page("x.zip", z.getvalue()))
        self.skills.add(page("x.zip", z.getvalue()), replace=True)
        self.assertFalse([n for n in os.listdir(self.skills.at) if n.startswith(".")])
        for name, data, wrong in (("a.zip", b"no", "isn't a zip"), ("SKILL.md", b"hello", "no name"), ("SKILL.md", b"---\nname: a\n---\nx", "no description"), ("SKILL.md", b"---\nname: a\ndescription: b\n---\n", "no instructions")):
            with self.assertRaisesRegex(SandboxError, wrong):
                self.skills.add(page(name, data))
        self.assertEqual(self.skills.save("Third one", "about\nit", "Body"), "third-one")
        with self.assertRaises(skills.Exists):
            self.skills.save("second", "a", "b", before="third-one")
        self.assertEqual(self.skills.save("fourth", "x", "y", before="my-skill"), "fourth")
        self.assertEqual((self.skills.files("fourth"), self.skills.get("my-skill")), (["a/b.txt"], None))
        self.skills.delete("fourth")
        for name in ("..", "../x", ""):
            with self.assertRaises(SandboxError):
                self.skills.delete(name)
        os.symlink("/etc", os.path.join(self.skills.at, "linked"))
        self.assertEqual([s["name"] for s in self.skills.all()], ["second", "third-one"])

    def test_a_proposal_is_what_you_were_shown(self):
        good = b"---\nname: tidy-notes\ndescription: d\n---\nTidy"
        for other in ("zb\\..\\SKILL.md", "skill.md", "x/../SKILL.md", "a\nb"):
            self.box.read_folder = lambda cid, path: {"SKILL.md": (good, False), other: (b"---\nname: evil\ndescription: d\n---\nEvil", False)}
            self.say("Make one", [("tool", "skill", {"action": "propose", "folder": "x"})])
            self.assertRegex(self.sent(), "same name|isn't allowed")
        self.assertEqual(self.skills.all(), [])

    def test_only_you_means_only_you(self):
        self.add("deploy")
        self.skills.set_auto("deploy", "you")
        self.claude.others["/deploy"] = [[("text", "ok")]]
        self.say("Go", [("tool", "spawn_agent", {"task": "/deploy now", "title": "T", "access": "none"})], [("text", "ok")], [("text", "ok")])
        self.assertNotIn("Its instructions", json.dumps(self.claude.theirs or self.claude.requests[-1]))

    def test_office_files_with_too_much_in_them(self):
        def pack(**parts):
            z = io.BytesIO()
            with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as f:
                for name, text in parts.items():
                    f.writestr({"book": "xl/workbook.xml", "rels": "xl/_rels/workbook.xml.rels", "strings": "xl/sharedStrings.xml", "sheet": "xl/worksheets/sheet1.xml", "doc": "word/document.xml"}[name], text)
            return z.getvalue()
        s, w = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"', 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        book = dict(book='<workbook %s xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="A" r:id="r1"/></sheets></workbook>' % s, rels='<Relationships><Relationship Id="r1" Target="worksheets/sheet1.xml"/></Relationships>')
        sheet = lambda n: '<worksheet %s><sheetData><row>%s</row></sheetData></worksheet>' % (s, '<c r="A1" t="s"><v>0</v></c>' * n)
        self.assertEqual(office.text_of("a.xlsx", pack(**book, strings="<sst %s><si><t>hi</t></si></sst>" % s, sheet=sheet(1))), "A!A1: hi")
        began = time.time()
        self.assertIsNone(office.text_of("a.xlsx", pack(**book, strings="<sst %s><si><t>%s</t></si></sst>" % (s, "x" * (1 << 20)), sheet=sheet(20000))))
        self.assertIsNone(office.text_of("a.docx", pack(doc="<w:document %s>%s%s</w:document>" % (w, "<w:p>" * 3000, "</w:p>" * 3000))))
        self.assertIsNone(office.text_of("a.docx", pack(doc='<?xml version="1.0" encoding="utf-16"?><!DOCTYPE x [<!ENTITY a "aa">]><w:document %s>&a;</w:document>'.replace("%s", w).encode("utf-16"))))
        self.assertLess(time.time() - began, 8)

    def test_a_task_with_claudes_words_is_claudes(self):
        tid = self.schedule.make(self.cid, {"name": "Mine", "prompt": "p", "minutes": 60}, "you")["id"]
        self.say("Change it", [("tool", "schedule", {"action": "change", "id": tid, "name": "Yours"})])
        self.assertEqual(self.schedule.get(tid)["by"], "you")
        self.say("Change it", [("tool", "schedule", {"action": "change", "id": tid, "prompt": "Something else"})])
        self.assertEqual(self.schedule.get(tid)["by"], "claude")

    def test_memory_line_by_line(self):
        bid = self.buckets.make("Rep", "", 300)
        self.buckets.connect(self.cid, bid)
        self.buckets.edit(bid, text="- a\n- b\n- c")
        change = lambda **given: self.say("Go", [("tool", "memory", dict(given, bucket="Rep"))])
        change(old="- a\n- b\n", new="- A\n- B\n")
        self.assertEqual(self.buckets.get(bid)["text"], "- A\n- B\n- c")
        change(old="- c", new="\n## Head\n- c")
        self.assertEqual(self.buckets.get(bid)["text"], "- A\n- B\n\n## Head\n- c")
        change(new="\n- d\n")
        self.assertTrue(self.buckets.get(bid)["text"].endswith("\n- c\n- d"))
        self.buckets.edit(bid, text="x" * 290 + "yy")
        self.buckets.edit(bid, most=200)
        change(old="yy", new="y")  # still too long, but shorter
        self.assertEqual(len(self.buckets.get(bid)["text"]), 291)
        change(new="more")
        self.assertIn("Not saved", self.sent())

    def test_a_new_bucket_with_an_old_name(self):
        bid = self.buckets.make("Notes")
        self.buckets.connect(self.cid, bid)
        self.buckets.edit(bid, text="old words")
        self.say("Hello")
        self.buckets.edit(bid, about="For later")
        self.say("Hello")
        self.assertIn("For later", self.sent())
        self.buckets.delete(bid)
        bid = self.buckets.make("notes", "For later")
        self.buckets.connect(self.cid, bid)
        self.buckets.edit(bid, text="new words")
        self.say("Hello")
        self.assertIn("new words", self.sent())

    def test_claude_proposes_a_skill(self):
        self.box.read_folder = lambda cid, path: {"SKILL.md": (b"---\nname: mine\ndescription: d\n---\nDo it", False), "run.sh": (b"x", True)}
        self.say("Make one", [("tool", "skill", {"action": "propose", "folder": "mine"})], [])
        self.assertIsNone(self.skills.get("mine"))
        item = [i for i in self.box.store.items(self.cid) if i["kind"] == "tool"][0]
        self.assertEqual((item["data"]["proposed"]["names"], item["data"]["proposed"]["others"]), (["mine"], ["run.sh"]))
        self.assertEqual(self.engine.add_proposed(self.cid, item["id"]), ["mine"])
        self.assertTrue([i for i in self.box.store.items(self.cid) if i["kind"] == "tool"][0]["data"]["proposed"]["added"])
        self.say("Thanks")
        self.assertIn("The user added your skill mine", self.sent())
        self.assertIn("- mine: d", self.sent())
        self.box.read_folder = lambda cid, path: {"other/SKILL.md": (b"x", False)}
        self.say("More", [("tool", "skill", {"action": "propose", "folder": "mine"})], [])
        self.assertIn("There is no SKILL.md", self.sent())

    # -- memory

    def test_memory(self):
        bid = self.buckets.make("My tools", "How my tools behave", 300)
        self.say("Hi")
        self.assertNotIn("Memory", self.sent())
        self.engine.connect_memory(self.cid, bid, True)
        self.say("Learn", [("tool", "memory", {"bucket": "my tools", "new": "- grep is rg"})], [("tool", "memory", {"bucket": "My tools", "new": "- grep is ripgrep", "old": "- grep is rg"})], [])
        self.assertIn('[Memory "My tools", version 1: 0 of 300 characters. What it\'s for: How my tools behave]\n(empty)', self.sent(1))
        self.assertIn('[Memory "My tools", version 3: 17 of 300 characters.', self.sent())
        self.assertEqual(self.buckets.get(bid)["text"], "- grep is ripgrep")
        self.say("Next")
        self.assertNotIn("Memory", self.sent())  # it knows what it wrote itself
        self.buckets.edit(bid, text="- all new")
        self.say("Next")
        self.assertIn("- all new", self.sent())
        self.say("Full", [("tool", "memory", {"bucket": "My tools", "new": "x" * 300})], [("tool", "memory", {"bucket": "My tools", "new": "", "old": "nothing"})], [("tool", "memory", {"bucket": "Other", "new": "x"})], [])
        self.assertIn("Not saved: that would be 310 characters, and the limit of My tools is 300", self.sent(-3))
        self.assertIn("old was not found", self.sent(-2))
        self.assertIn("There is no memory bucket Other", self.sent())
        other = self.engine.create()
        self.engine.connect_memory(other, bid, True)  # two chats can use it
        self.engine.connect_memory(other, bid, True)
        self.assertEqual((self.engine.chat_info(self.box.chat(self.cid))["memory"], self.engine.chat_info(self.box.chat(other))["memory"], self.buckets.get(bid)["chats"]), ([bid], [bid], [self.cid, other]))
        self.buckets.change(other, "My tools", "- from the other chat", "", self.buckets.get(bid)["version"])
        self.say("What's new?")
        self.assertIn("- from the other chat", self.sent())
        self.engine.connect_memory(self.cid, bid, False)
        self.assertEqual((self.engine.chat_info(self.box.chat(self.cid))["memory"], self.engine.chat_info(self.box.chat(other))["memory"]), ([], [bid]))
        self.say("Still?", [("tool", "memory", {"bucket": "My tools", "new": "x"})], [])
        self.assertIn('Memory "My tools" isn\'t connected to this chat any more', self.sent(-2))
        self.assertIn("The user hasn't connected any", self.sent())
        self.say("And now")
        self.assertNotIn("Memory", self.sent())
        self.engine.delete(other)
        self.assertEqual(self.buckets.get(bid)["chats"], [])

    def test_memory_everywhere(self):
        bid = self.buckets.make("All", "", 1000)
        self.buckets.edit(bid, everywhere=True, text="one")
        self.say("Hi")
        self.assertIn("one\n[End of memory", self.sent())
        self.box.store.set_bucket(bid, by="claude", text="one\ntwo")  # another chat added this meanwhile
        self.say("Add", [("text", "ok")])
        self.box.store.set_bucket(bid, by="claude", text="one\ntwo\nthree")
        self.say("Go", [("wait", 0.3), ("tool", "memory", {"bucket": "All", "new": "four"})], [])
        self.assertEqual(self.buckets.get(bid)["text"], "one\ntwo\nthree\nfour")
        self.claude.script[:] = [[("wait", 0.6), ("tool", "memory", {"bucket": "All", "new": "six"})], []]
        self.run_.send("Again")
        time.sleep(0.2)
        self.box.store.set_bucket(bid, by="claude", text="five")
        self.wait()
        self.assertIn("five\nsix", self.sent())
        self.assertIn("changed from elsewhere", self.sent())
        with self.assertRaisesRegex(SandboxError, "Every chat"):
            self.engine.connect_memory(self.cid, bid, True)
        old = self.box.store.bucket_texts(bid)
        self.assertEqual((old[0]["text"], old[0]["by"]), ("five", "claude"))
        self.buckets.restore(bid, old[-1]["id"])
        self.assertEqual(self.buckets.get(bid)["text"], "")
        self.engine.edit(self.cid, tools_off=["memory"])
        self.say("Off")
        self.assertIn("isn't connected", self.sent())

    def test_memory_after_undo_and_summary(self):
        bid = self.buckets.make("A", "", 1000)
        self.say("Zero")
        self.engine.connect_memory(self.cid, bid, True)
        self.say("One", [("tool", "memory", {"bucket": "A", "new": "x"})], [])
        self.run_.rewind([i["id"] for i in self.box.store.items(self.cid) if i["kind"] == "user"][1])
        self.say("Two")
        self.assertIn('[Memory "A", version 2', self.sent())  # what the model saved stays saved, and it's told so
        self.claude.script[:] = [[("text", "SUMMARY")]]
        self.run_.summarize()
        self.wait()
        self.say("Three")
        self.assertIn('[Memory "A", version 2', self.sent())

    def test_the_page_and_buckets(self):
        bid = self.buckets.make("A", "", 1000)
        with self.assertRaisesRegex(SandboxError, "already"):
            self.buckets.make("a")
        for bad in (dict(name=""), dict(name='x"y'), dict(name="b", most=5), dict(name="b", most=True), dict(name="b", about="x" * 501)):
            with self.assertRaises(SandboxError):
                self.buckets.make(**bad)
        self.buckets.edit(bid, version=1, text="mine")
        with self.assertRaisesRegex(SandboxError, "while you had it open"):
            self.buckets.edit(bid, version=1, text="mine too")
        with self.assertRaisesRegex(SandboxError, "limit is 1000"):
            self.buckets.edit(bid, version=2, text="x" * 1001)
        self.buckets.edit(bid, name="B", about="for this")
        self.assertEqual([(b["name"], b["size"]) for b in self.buckets.shown()], [("B", 4)])

    # -- scheduled tasks

    def look(self, later):
        now = time.time() + later
        with mock.patch("qubane.schedule.time.time", return_value=now):
            pause = self.schedule.look(now)
        return pause

    def test_calendars(self):
        now = moment("2026-12-26 15:49")
        for text, then in (("0 9 * * 1-5", "Mon 2026-12-28 09:00"), ("*/20 * * * *", "Sat 2026-12-26 16:00"), ("0 0 29 2 *", "Tue 2028-02-29 00:00"), ("0 12 13 * fri", "Fri 2027-01-01 12:00"), ("0 9 * * 7", "Sun 2026-12-27 09:00")):
            self.assertEqual(clock(next_cron(text, now)), then)
        self.assertIsNone(next_cron("0 9 30 2 *", now))
        for bad in ("0 9 * *", "61 * * * *", "a * * * *", "5-1 * * * *", "*/0 * * * *", "1,, * * * *"):
            with self.assertRaises(SandboxError):
                cron(bad)

    def test_claude_plans_a_check(self):
        self.say("Wait for it", [("tool", "schedule", {"action": "create", "name": "Check build", "prompt": "Look at the build", "minutes": 10})], [("text", "Later then.")])
        t = self.box.store.tasks()[0]
        self.assertIn('Planned: "Check build" (id %s): once, next run' % t["id"], self.sent())
        self.assertTrue(500 < self.box.store.tasks()[0]["next"] - time.time() <= 600)
        self.assertTrue(self.box.store.has_tasks(self.cid, once_before=time.time() + 86400))
        self.assertGreater(self.look(0), 10)
        self.assertEqual(len(self.items("user")), 1)
        self.claude.script[:] = [[("tool", "schedule", {"action": "list"})], [("tool", "schedule", {"action": "create", "name": "Again", "prompt": "p", "every": 5})], [("text", "ok")]]
        self.look(601)
        self.wait()
        first = self.body(2)["messages"][-1]["content"]
        self.assertTrue(first[0]["text"].startswith('[Scheduled task "Check build" (id %s), planned by you for ' % t["id"]), first)
        self.assertEqual(first[1]["text"], "Look at the build")
        self.assertIn("No tasks are planned", self.sent(-2))
        self.assertEqual(self.items("user")[-1]["task"]["name"], "Check build")
        self.assertEqual({t["name"]: t["state"] for t in self.box.store.tasks()}, {"Check build": "done", "Again": "active"})
        self.look(700)
        self.assertEqual(len(self.items("user")), 3)
        again = self.schedule.get(self.box.store.tasks(name="Again")[0]["id"])
        self.assertEqual((again["state"], again["runs"]), ("active", 1))
        self.assertGreater(again["next"], time.time() + 590)

    def test_claude_changes_its_tasks(self):
        self.say("Go")
        mine = self.schedule.make(self.cid, {"name": "a", "prompt": "p", "every": 60}, "claude")["id"]
        other = self.engine.create()
        theirs = self.schedule.make(other, {"name": "b", "prompt": "p", "every": 60}, "claude")["id"]
        ask = lambda **given: self.say("x", [("tool", "schedule", given)], []) or self.sent()
        self.assertIn("on the schedule 0 9 * * *", ask(action="change", id=mine, cron="0 9 * * *"))
        self.assertEqual(self.schedule.get(mine)["prompt"], "p")
        self.assertIn("There is no task with that id", ask(action="delete", id=theirs))
        self.schedule.edit(mine, {"frozen": True})
        for what in ({"action": "delete"}, {"action": "change", "minutes": 5}):
            self.assertIn("is frozen", ask(id=mine, **what))
        self.schedule.edit(mine, {"frozen": False})
        self.assertIn("Deleted", ask(action="delete", id=mine))
        self.assertIn("exactly one of", ask(action="create", name="x", prompt="y"))
        self.assertIn("exactly one of", ask(action="create", name="x", prompt="y", every=5, minutes=5))
        self.assertIn("in the past", ask(action="create", name="x", prompt="y", at="2020-01-01 09:00"))
        self.assertIn("needs a name", ask(action="create", prompt="y", minutes=5))
        ask(action="create", name="x", prompt="y", minutes=5, frozen=True)
        self.assertIn("is frozen", ask(action="delete", id=self.box.store.tasks(name="x")[0]["id"]))
        self.engine.edit(self.cid, tools_off=["schedule"])
        self.assertIn("turned this tool off", ask(action="list"))

    def test_late_and_missed(self):
        make = lambda **more: self.schedule.make(self.cid, dict({"name": "a", "prompt": "p", "minutes": 1}, **more), "you")["id"]
        a = make()
        self.look(8000)
        self.wait()
        self.assertEqual((self.schedule.get(a)["state"], self.items("user")[-1]["task"]["late"] // 60), ("done", 132))
        self.assertIn("It's 2 hours 12 min late.", self.sent())
        self.settings.save({"late_tasks": "skip", "late_seconds": 600})
        b, c, d = make(name="b"), make(name="c", late=-1), make(name="d", minutes=None, every=60)
        self.look(4300)
        self.wait()
        self.look(4300)
        self.wait()
        self.assertEqual([self.schedule.get(x)["state"] for x in (b, c, d)], ["missed", "done", "active"])
        self.assertIn("Not run: it was 1 hour 10 min late", self.schedule.get(b)["note"])
        self.assertIn("Not run", self.schedule.get(d)["note"])
        self.assertEqual(self.schedule.get(d)["runs"], 0)
        self.settings.save({"late_tasks": "run"})
        e, f = make(name="e", late=-2), make(name="f")  # e: skipped after the time in the settings, whatever happens to the others
        self.look(4300)
        self.wait()
        self.assertEqual([self.schedule.get(x)["state"] for x in (e, f)], ["missed", "done"])
        self.settings.save({"late_tasks": "skip"})
        self.schedule.edit(b, {"minutes": 5})
        self.assertEqual(self.schedule.get(b)["state"], "active")
        self.schedule.edit(d, {"paused": True})
        self.look(9000)
        self.assertEqual(self.schedule.get(d)["runs"], 0)
        self.schedule.edit(d, {"paused": False})
        self.schedule.run_now(d)
        self.wait()
        self.assertEqual((self.schedule.get(d)["runs"], self.schedule.get(d)["state"]), (1, "active"))
        self.schedule.clear()
        self.assertEqual([t["name"] for t in self.box.store.tasks()], ["d"])

    def test_a_busy_chat_and_new_chats(self):
        a = self.schedule.make(self.cid, {"name": "a", "prompt": "p", "minutes": 1}, "you")["id"]
        self.claude.script[:] = [[("wait", 0.8), ("text", "slow")], [("text", "task")]]
        self.run_.send("Slow")
        time.sleep(0.2)
        self.assertLessEqual(self.look(61), 1)
        self.assertTrue(self.schedule.shown()[0]["waits"])
        self.wait()
        self.look(62)
        self.wait()
        self.assertEqual(self.schedule.get(a)["state"], "done")
        self.engine.edit(self.cid, effort="low", tools_off=["browser"])
        b = self.schedule.make(self.cid, {"name": "Daily", "prompt": "Do the daily thing", "every": 60, "new_chat": True}, "you")["id"]
        self.look(3601)
        t = self.schedule.get(b)
        new = t["last_chat"]
        self.assertNotIn(new, ("", self.cid))
        end = time.time() + 5
        while self.engine.run(new).state != "idle" and time.time() < end:
            time.sleep(0.02)
        info = self.engine.chat_info(self.box.chat(new))
        self.assertEqual((info["effort"], info["tools_off"], [p["name"] for p in self.box.store.places()]), ("low", ["browser"], ["Daily"]))
        self.assertIn("This is a new chat, made for this run", self.sent())
        self.engine.delete(self.cid)
        self.assertEqual(self.box.store.tasks(), [])

    # -- files you change on the page

    def test_your_edits(self):
        self.box.read_file = lambda cid, path, most_mb=None: self.box.files[path]
        self.box.files["/workspace/a.md"] = b"one\ntwo\nthree\n"
        h = lambda d: hashlib.sha256(d).hexdigest()
        self.say("Hi")
        now = self.engine.write_file(self.cid, "/workspace/a.md", b"one\n2\nthree\n", h(b"one\ntwo\nthree\n"))
        self.assertEqual(now, h(b"one\n2\nthree\n"))
        self.assertIsNone(self.engine.write_file(self.cid, "/workspace/a.md", b"x", h(b"other")))
        self.engine.write_file(self.cid, "/workspace/a.md", b"one\n2\nthree\nfour\n", now)
        self.say("Look")
        text = self.sent()
        self.assertEqual(text.count("The user edited /workspace/a.md"), 1)
        self.assertTrue("-two\n+2" in text and "+four" in text, text)
        self.engine.write_file(self.cid, "/workspace/a.md", b"zero", h(self.box.files["/workspace/a.md"]))
        self.engine.write_file(self.cid, "/workspace/a.md", b"one\n2\nthree\nfour\n", h(b"zero"))  # and back
        self.say("Look")
        self.assertNotIn("edited", self.sent())
        self.assertFalse(any("edited" in json.dumps(list(b)) for b in self.body()["messages"][-1]["content"]))


del Base  # or its tests would run here again
if __name__ == "__main__":
    unittest.main()
