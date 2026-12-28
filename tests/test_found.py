"""Bugs that a review found, so that they don't come back."""

import contextlib
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from unittest import mock

from qubane import places, schedule as S
from qubane.images import Images
from qubane.sandbox import Sandbox, SandboxError
from tests.fake_openai import FakeOpenAI
from tests.test_chat import Base, NoContainer


class Found(Base):
    def users(self):
        return [i["id"] for i in self.box.store.items(self.cid) if i["kind"] == "user"]

    def until(self, what, seconds=15):
        end = time.time() + seconds
        while time.time() < end:
            if what():
                return
            time.sleep(0.01)
        self.fail("it didn't happen: %s" % self.kinds())

    def test_task_that_fails_in_the_summary(self):
        self.claude.usage = {"input_tokens": 900}
        self.say("Hi")
        self.settings.context_tokens = 1000
        tid = self.engine.schedule.make(self.cid, {"name": "Night", "prompt": "do it", "every": 5}, "you")["id"]
        self.claude.script[:] = [[("error", 429, "rate_limit_error", "limit")]]
        self.engine.schedule.look(time.time() + 301)
        self.wait()
        self.assertIn("ended with an error", self.engine.schedule.get(tid)["note"])

    def approve_while(self, what):
        path = tempfile.mkdtemp()
        def add(cid, p, level, name=None, confirmed=False, seen=None):
            time.sleep(0.6)
            self.box.store.add_folder(cid, "docs", "linux", p, level)
            return {"name": "docs", "path": p}
        self.box.look_at_folder = lambda p, level: {"path": p, "kind": "linux", "risk": "", "reason": "", "warnings": []}
        self.box.add_folder = add
        self.claude.script[:] = [[("tool", "request_folder", {"path": path, "reason": "x"})], [("text", "ok")]]
        self.run_.send("Look")
        self.wait("waiting")
        n = self.box.store.items(self.cid)[-1]["id"]
        t = threading.Thread(target=lambda: self.run_.answer(n, True)); t.start()
        time.sleep(0.2)
        what()
        t.join(); self.wait()
        if len(self.claude.requests) < 2:
            self.say("And now?")
        self.assertEqual(len(self.box.store.folders(self.cid)), 1)
        self.assertIn("/shared/docs, read-only", json.dumps(self.body()["messages"]))

    def test_approve_then_message(self):
        self.approve_while(lambda: self.run_.send("Hurry please"))

    def test_approve_then_stop(self):
        self.approve_while(lambda: self.run_.stop())

    def test_writer_at_its_limit(self):
        ai = FakeOpenAI(); self.addCleanup(ai.close); ai.most = 30000
        sid = self.engine.links.set_service("openai", "Local", ai.url + "/v1", "key")
        self.engine.links.keep(sid, [{"id": "llama", "name": "Llama"}])
        for n in range(3):
            self.say("message %d " % n + "x" * 20000)
        limit = [("error", 429, "rate_limit_error", "resets at 5pm")]
        self.engine.edit(self.cid, model=sid + ":llama")
        for _ in range(2):
            self.say("Go on", *[limit] * 5)
        self.assertEqual((len(self.items("error")), len(self.items("text"))), (0, 5))

    def test_money_twice(self):
        self.say("First")
        self.claude.others["dig"] = [[("text", "found")]]
        self.say("Go", [("tool", "spawn_agent", {"task": "dig", "title": "Dig", "access": "none"})], [("text", "ok")])
        self.until(lambda: self.run_.state == "idle" and not self.run_.team.active() and not self.run_.pending())
        store = self.engine.store
        store.spend(store.children(self.cid)[0], 0, 3.5)
        def no(*a, **k): raise SandboxError("Files are open")
        with mock.patch.object(self.box, "delete", no):
            self.run_.rewind(self.users()[1])
        self.assertEqual(store.cost(self.cid), 3.5)

    def test_going_back_twice_with_a_message_between(self):
        self.say("First")
        self.say("Second")
        self.say("Third", [("tool", "shell", {"command": "rm x"})], [("text", "ok")])
        ids = self.users()
        self.run_.rewind(ids[2])
        self.say("Third again")
        self.assertIn("what you changed then", self.claude.last())
        self.run_.rewind(ids[1])
        self.say("Other")
        self.assertIn("what you changed then", json.dumps(self.body()["messages"]))

    def test_notes_after_a_summary(self):
        self.say("Hi")
        self.run_.note("[NOTE BEFORE]")
        self.claude.script[:] = [[("text", "SUMMARY")]]
        self.run_.summarize(); self.wait()
        self.run_.note("[The user rejected these changes of yours, and they are undone, in /shared/x: a.txt.]")
        self.say("Go on")
        self.assertIn("NOTE BEFORE", self.claude.last())
        self.assertIn("rejected", self.claude.last())

    def test_own_files_after_a_crash(self):
        did = []
        store = self.box.store
        child = store.new_chat("Build", parent=self.cid, mode="own")
        store.add_item(self.cid, "tool", {"name": "spawn_agent", "input": {"task": "Build", "title": "Build", "access": "own"}, "state": "done", "child": child, "agent": "working"})
        store.add_item(child, "user", {"text": "Build", "state": "sent"})
        store.update(child, working=1, used=time.time() + 5)
        os.makedirs(self.box._dir(child, "work"))
        def drop(box, cid):
            did.append(("drop_files", cid)); shutil.rmtree(box._dir(cid), ignore_errors=True)
        def take(box, c, p, name):
            did.append(("take_back", c)); return "/workspace/agents/Build", []
        with mock.patch.object(NoContainer, "drop_files", drop), mock.patch.object(NoContainer, "take_back", take):
            self.start_engine()          # after a crash
            self.engine.snapshot(self.cid)  # you open the chat
            time.sleep(0.5)
        self.assertEqual([d[0] for d in did], ["take_back", "drop_files"])

    def test_too_long_twice_in_one_turn(self):
        long = [("error", 400, "invalid_request_error", "prompt is too long: 1000001 tokens > 1000000")]
        run = [("tool", "shell", {"command": "ls"})]
        self.say("Go", long, [("text", "SUMMARY 1")], run, run, long, [("text", "SUMMARY 2")], [("text", "done")])
        self.assertEqual((len(self.items("error")), len(self.items("summary"))), (0, 2))

    def test_summarize_after_an_error_loses_the_question(self):
        self.say("One")
        self.say("PAINT IT", [("error", 529, "overloaded_error", "x")])
        self.claude.script[:] = [[("text", "SUMMARY")]]
        self.run_.summarize(); self.wait()
        n = len(self.claude.requests)
        self.assertTrue(self.items("error")[0]["retry"])
        self.run_.retry(); self.wait(); time.sleep(0.2)
        self.assertEqual(len(self.claude.requests), n + 1)
        self.assertIn("PAINT IT", self.claude.last())

    def test_new_chat_is_offline(self):
        self.engine.edit(self.cid, offline=True)
        cid = self.engine.create(reuse=True, have=self.cid)
        self.assertEqual((cid, self.box.offline(cid)), (self.cid, False))

    def test_pause_skips_a_run(self):
        tid = self.engine.schedule.make(self.cid, {"name": "a", "prompt": "p", "every": 1440}, "you")["id"]
        self.box.store.set_task(tid, next=time.time() + 3600)
        self.engine.schedule.edit(tid, {"paused": True})
        self.engine.schedule.edit(tid, {"paused": False})
        hours = (self.engine.schedule.get(tid)["next"] - time.time()) / 3600
        self.assertAlmostEqual(hours, 1, 1)

    def test_held_for_ever(self):
        self.claude.script[:] = [[("tool", "shell", {"command": "nap 0.5"})], [("text", "One.")]]
        self.run_.send("Go"); self.wait("tool")
        self.run_.send("later")
        self.run_.revise(self.users()[-1], True)  # you click Edit, and close the tab
        self.wait()
        self.start_engine()
        self.engine.schedule.make(self.cid, {"name": "Night", "prompt": "do it", "every": 5}, "you")
        self.engine.schedule.look(time.time() + 301); self.wait(); time.sleep(.2)
        self.say("Hello?"); self.run_.send_now(); time.sleep(.2)
        self.assertNotIn("waiting", [u["state"] for u in self.items("user")])

    def test_waits_after_a_change(self):
        tid = self.engine.schedule.make(self.cid, {"name": "a", "prompt": "p", "minutes": 1}, "you")["id"]
        self.claude.script[:] = [[("wait", 1), ("text", "x")]]
        self.run_.send("Go")
        self.engine.schedule.look(time.time() + 61)
        self.engine.schedule.edit(tid, {"minutes": 600})
        self.wait()
        self.assertFalse(self.engine.schedule.shown()[0]["waits"])

    def test_stop_just_before_a_tool(self):
        real, once = self.run_.set_state, []
        def set_state(state):
            if state == "tool" and not once:
                once.append(1); self.run_.stop()
            real(state)
        self.run_.set_state = set_state
        self.claude.script[:] = [[("tool", "shell", {"command": "ls"})], [("text", "NEVER")]]
        start = self.box.start
        def slow(cid):
            time.sleep(0.6); return start(cid)
        self.box.start = slow
        self.run_.send("Go")
        self.until(lambda: once); time.sleep(.2)
        state = self.run_.state
        self.run_.send("Do this instead"); self.wait(); time.sleep(.3)
        self.assertEqual((state, self.items("user")[-1]["state"]), ("stopping", "sent"))

    def test_result_of_something_undone(self):
        self.say("First")
        self.claude.others.update(A1=[[("wait", 9), ("text", "a")]], B1=[[("wait", 1.0), ("text", "RESULT OF B")]])
        sp = lambda t: ("tool", "spawn_agent", {"task": t, "title": t, "access": "none"})
        self.say("Go", [sp("A1"), sp("B1")], [("text", "Started.")])
        real = self.box.delete
        def slow(cid, keep_archive=True):
            time.sleep(1.5); real(cid)
        self.box.delete = slow
        n = len(self.claude.requests)
        self.claude.script[:] = [[("wait", 3), ("text", "I GO ON BY MYSELF")]]
        self.run_.rewind(self.users()[1])
        state = self.run_.state
        time.sleep(.3)
        self.assertEqual((state, len(self.claude.requests)), ("idle", n))
        self.assertNotIn("RESULT OF B", json.dumps(self.run_.pending()))
        self.wait()

    def test_small_things(self):
        self.assertEqual(sorted(["b", "5²", "10", "9"], key=places.order), ["5²", "9", "10", "b"])
        self.box.files["/a"] = b"a\r\nb"
        self.engine.tools.run(self.cid, "edit", {"path": "/a", "old": "b", "new": "b\nc"}, None, threading.Event())
        self.assertEqual(self.box.files["/a"], b"a\r\nb\r\nc")

    def test_two_oclock_twice(self):
        os.environ["TZ"] = "Europe/Berlin"; time.tzset()
        try:
            t = S.moment("2027-10-31 00:30"); out = []
            for _ in range(4):
                t = S.next_cron("0 1,2 * * *", t); out.append(time.strftime("%d %H:%M %Z", time.localtime(t)))
            self.assertEqual(out, ["31 01:00 CEST", "31 02:00 CEST", "01 01:00 CET", "01 02:00 CET"])
        finally:
            del os.environ["TZ"]; time.tzset()

    def test_message_to_one_that_is_stopped_while_it_starts(self):
        self.claude.others["T1"] = [[("text", "ok")]]
        self.box.give_copy = lambda *a: time.sleep(1); self.box.drop_files = lambda c: None; self.box.take_back = lambda *a: (None, [])
        self.say("Go", [("tool", "spawn_agent", {"task": "T1", "title": "T1", "access": "own"})], [("text", "ok")])
        m = next(iter(self.run_.team.members.values()))
        self.run_.team.halt(m)
        self.run_.team._message(m, "do it differently")
        time.sleep(2)
        self.until(lambda: self.claude.theirs)
        self.assertIn("do it differently", json.dumps(self.claude.theirs))

    def test_error_button_after_results(self):
        self.claude.others["T1"] = [[("wait", .6), ("text", "One.")]]
        self.say("Go", [("tool", "spawn_agent", {"task": "T1", "title": "T1", "access": "none"})], [("error", 400, "invalid_request_error", "bad")])
        time.sleep(1.2); self.wait()
        self.assertEqual([e.get("retry") for e in self.items("error")], [False])

    def test_task_with_a_disk_error(self):
        tid = self.engine.schedule.make(self.cid, {"name": "a", "prompt": "p", "minutes": 1}, "you")["id"]
        with mock.patch.object(self.engine.store, "add_item", side_effect=sqlite3.OperationalError("disk full")):
            self.engine.schedule.look(time.time() + 61)
        self.assertIn("disk full", self.engine.schedule.get(tid)["note"])

    def test_one_that_can_not_start_is_not_tried_for_ever(self):
        tries = []
        def give(*a):
            tries.append(1); time.sleep(0.3); raise SandboxError("There is no space.")
        self.box.give_copy = give; self.box.drop_files = lambda c: None
        self.say("Go", [("tool", "spawn_agent", {"task": "T1", "title": "T1", "access": "own"})], [("text", "ok")])
        m = next(iter(self.run_.team.members.values()))
        self.run_.team._message(m, "and this")  # while it starts
        time.sleep(1.2)
        self.assertEqual((len(tries), m.state), (1, "failed"))

    def test_message_to_one_that_is_stopped_while_it_starts_again(self):
        self.claude.others["T1"] = [[("text", "ok")]]
        self.box.give_copy = lambda *a: time.sleep(0.4); self.box.drop_files = lambda c: None; self.box.take_back = lambda *a: (None, [])
        self.say("Go", [("tool", "spawn_agent", {"task": "T1", "title": "T1", "access": "own"})], [("text", "ok")])
        m = next(iter(self.run_.team.members.values()))
        self.until(lambda: m.state == "done")
        self.run_.team._message(m, "more")
        self.run_.team.halt(m)
        self.run_.team._message(m, "do it differently")
        self.until(lambda: "do it differently" in json.dumps(self.claude.theirs))
        self.until(lambda: m.state == "done")

    def test_two_oclock_twice_and_late(self):
        os.environ["TZ"] = "Europe/Berlin"; time.tzset()
        try:
            first = 1824940800  # 2027-10-31 02:00, summer time
            self.assertEqual(time.strftime("%d %H:%M %Z", time.localtime(first)), "31 02:00 CEST")
            for late in 0, 61, 3599:
                then = self.engine.schedule._after({"cron": "0 2 * * *", "every": None, "next": first}, first + late)
                self.assertEqual(time.strftime("%d %H:%M %Z", time.localtime(then)), "01 02:00 CET")
        finally:
            del os.environ["TZ"]; time.tzset()

    def layer(self, real, entries):
        """A reviewed folder, and what the root helper would say about Claude's layer. Returns what it's told to drop."""
        self.box.store.add_folder(self.cid, "docs", "linux", real, "review")
        dropped = []
        def ask(what, *args, stdin=None, timeout=0):
            if what == "review-drop":
                dropped.extend(json.loads(stdin))
            return b"" if what != "review-list" else b"".join(json.dumps({k: v for k, v in e.items() if k != "content" or args[-1]}).encode() + b"\n" + (b"x" * e["size"] if args[-1] and e.get("content") else b"") for e in entries)
        self.box._ask_root, self.box._root, self.box._disk_up = ask, lambda *a, **k: True, lambda *a, **k: None
        return dropped

    @staticmethod
    def entry(path, kind="file"):
        return dict({"path": path, "kind": kind, "stamp": path}, **({"size": 1, "mode": 0o644, "content": True} if kind == "file" else {"fresh": path == "f"}))

    def test_a_part_of_a_folder_that_took_the_place_of_a_file(self):
        real = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, real)
        dropped = self.layer(real, [self.entry("f", "folder"), self.entry("f/.git", "folder"), self.entry("f/.git/HEAD"), self.entry("f/a"), self.entry("f/b")])
        r = self.box.review(self.cid, "docs")
        self.assertEqual([c["path"] for c in r["changes"]], ["f/a", "f/b"])
        seen = lambda: {d["path"]: d["seen"] for d in dropped if d}["f"]
        self.box.review_finish(self.cid, "docs", r["token"], [0, 1], False)
        self.assertEqual(sorted(seen()), ["f", "f/a", "f/b"])  # .git can't be reviewed, so it isn't lost silently
        dropped.clear()
        r = self.box.review(self.cid, "docs")
        self.box.review_finish(self.cid, "docs", r["token"], [0], True)
        self.assertEqual(sorted(seen()), ["f", "f/a"])  # so it no longer hides f/a, and f/b stays

    def test_a_list_that_is_cut_off_deletes_nothing(self):
        real = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, real)
        os.mkdir(real + "/f"); open(real + "/f/kept", "w").close()
        entries = [self.entry("f", "folder"), self.entry("f/a")]
        self.layer(real, entries)
        self.assertEqual([(c["path"], c["what"]) for c in self.box.review(self.cid, "docs")["changes"]], [("f/a", "new"), ("f/kept", "deleted")])
        entries.append({"path": "", "kind": "more"})
        self.assertEqual([(c["path"], c["what"]) for c in self.box.review(self.cid, "docs")["changes"]], [("f/a", "new")])
        self.assertEqual(self.box.reviews.note(self.cid, self.box.store.folders(self.cid)[0]), 1)

    def test_helper_leaves_very_long_paths(self):
        where = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "qubane-helper")
        helper = {"__name__": "helper"}
        with open(where, encoding="utf-8") as f:
            exec(compile(f.read(), where, "exec"), helper)
        self.assertFalse(helper["Chat"].take(None, -1, b"x", "d/" * 2049, {}))  # else each level of a deep folder keeps a longer one in memory

    def test_download_that_takes_too_long(self):
        images = Images(self.box)
        for said, why in (("net/http: TLS handshake timeout", "internet"), ("installing timeout-tools", "qubane.log")):
            with mock.patch("qubane.images.subprocess.Popen") as p, self.assertLogs("qubane"):
                p.return_value.__enter__.return_value = mock.Mock(stdout=[said + "\n"], returncode=1)
                with self.assertRaisesRegex(SandboxError, why):
                    images.build("base")

    def test_the_order_of_the_chats(self):
        """Only a turn moves a chat up. Its files, terminal, container and settings don't."""
        store, first = self.box.store, self.cid
        second = self.engine.create()
        self.say("hi", [("text", "ok")])
        order = lambda: [c["id"] for c in sorted(self.engine.chats()["chats"], key=lambda c: -c["talked"])]
        self.assertEqual((order(), [c["id"] for c in store.chats()]), ([first, second], [first, second]))
        store.update(second, state="ready")
        with mock.patch.multiple(self.box, _lock=lambda *a, **k: contextlib.nullcontext()):
            with Sandbox.using(self.box, second):
                pass
        self.engine.edit(second, pinned=True)
        self.engine.edit(second, pinned=False)
        self.engine.schedule.delete(self.engine.schedule.make(second, {"name": "n", "prompt": "p", "every": 60}, "you")["id"])
        self.engine.tidy()
        self.assertGreater(store.chat(second)["used"], store.chat(first)["used"])
        self.assertEqual(order(), [first, second])
        run = self.engine.run(second)
        run._start(again=True)
        run.thread.join(15)
        self.assertEqual(order(), [second, first])

    def test_whose_files_are_deleted(self):
        """The days count from the last message, and pinned chats and those with a task, also a paused one, keep their files."""
        store, day = self.box.store, 86400
        self.say("hi", [("text", "ok")])
        store.update(self.cid, state="ready")
        with store.db() as db:
            db.execute("UPDATE chats SET created = ?", (time.time() - 100 * day,))
        gone = lambda days=15: Sandbox.expire(self.box, time.time() + days * day, only=self.cid)
        with mock.patch.multiple(self.box, _root=lambda *a, **k: None, _remove_container=lambda cid: None, _drop_image=lambda cid: None):
            self.assertEqual(gone(13), [])  # made long ago, but the message is new
            self.engine.edit(self.cid, pinned=True)
            self.assertEqual(gone(), [])
            store.update(self.cid, used=time.time() - 50 * day)
            self.engine.edit(self.cid, pinned=False)
            self.assertEqual(gone(0), [])  # not at once
            tid = self.engine.schedule.make(self.cid, {"name": "n", "prompt": "p", "every": 60}, "you")["id"]
            self.engine.schedule.edit(tid, {"paused": True})
            store.update(self.cid, used=time.time() - 50 * day)
            self.assertEqual(gone(0), [])
            self.engine.schedule.delete(tid)
            self.assertEqual(gone(0), [])
            for given, state in (({"new_chat": True}, "done"), ({"late": 60}, "missed")):  # one that ends by itself, without a message here
                tid = self.engine.schedule.make(self.cid, dict(given, name="n", prompt="p", minutes=1), "you")["id"]
                store.update(self.cid, used=time.time() - 50 * day)
                self.assertEqual(gone(0), [])
                self.engine.schedule.look(time.time() + 600)
                self.assertEqual((self.engine.schedule.get(tid)["state"], gone(0)), (state, []))
            self.assertEqual(gone(), [self.cid])
