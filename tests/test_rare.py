"""What happens rarely: errors at a bad moment, things undone while they run, clocks that change."""

import contextlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from unittest import mock

from qubane import places, schedule as S
from qubane.agents import Team
from qubane.images import Images
from qubane.sandbox import Sandbox, SandboxError
from tests.fake_openai import FakeOpenAI
from tests.test_chat import Base, NoContainer


class Rare(Base):
    def users(self):
        return [i["id"] for i in self.box.store.items(self.cid) if i["kind"] == "user"]

    def until(self, what, seconds=15):
        end = time.time() + seconds
        while time.time() < end:
            if what():
                return
            time.sleep(0.01)
        self.fail("it didn't happen: %s" % self.kinds())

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

    def layer(self, real, entries):
        """A reviewed folder, and what the root helper would say about the model's layer. Returns what it's told to drop."""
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


class Conversation(Rare):
    """What is said, when something goes wrong or is undone."""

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

    def test_nobody_is_asked_for_a_summary_of_nothing(self):
        """Right after a summary, the model before knows nothing of the chat, and what you wrote for the new one isn't for it."""
        ai = FakeOpenAI(); self.addCleanup(ai.close); ai.most = 30000
        sid = self.engine.links.set_service("openai", "Local", ai.url + "/v1", "key")
        self.engine.links.keep(sid, [{"id": "llama", "name": "Llama"}])
        self.say("First")
        self.claude.script[:] = [[("text", "SUMMARY")]]
        self.run_.summarize(); self.wait()
        self.engine.edit(self.cid, title="T", model=sid + ":llama")
        asked = len(self.claude.requests)
        self.say("x" * 40000)
        self.assertEqual((len(self.claude.requests), [i["state"] for i in self.items("summary")]), (asked, ["done", "done"]))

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

    def test_notes_after_a_summary(self):
        self.say("Hi")
        self.run_.note("[NOTE BEFORE]")
        self.claude.script[:] = [[("text", "SUMMARY")]]
        self.run_.summarize(); self.wait()
        self.run_.note("[The user rejected these changes of yours, and they are undone, in /shared/x: a.txt.]")
        self.say("Go on")
        self.assertIn("NOTE BEFORE", self.claude.last())
        self.assertIn("rejected", self.claude.last())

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
            did.append(("take_back", c)); return "/workspace/agents/Build", [], []
        with mock.patch.object(NoContainer, "drop_files", drop), mock.patch.object(NoContainer, "take_back", take):
            self.start_engine()          # after a crash
            self.engine.snapshot(self.cid)  # you open the chat
            time.sleep(0.5)
        self.assertEqual([d[0] for d in did], ["take_back", "drop_files"])

    def test_new_chat_is_offline(self):
        self.engine.edit(self.cid, offline=True)
        cid = self.engine.create(reuse=True, have=self.cid)
        self.assertEqual((cid, self.box.offline(cid)), (self.cid, False))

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

    def test_what_waits_behind_a_message_you_change(self):
        """However you let go of it, all that waited goes out. Not when you stopped the chat."""
        for how, there in (("save", ["A!", "B"]), ("cancel", ["A", "B"]), ("take it back", ["B"]), ("cancel after a stop", [])):
            before = len(self.items("user"))
            self.claude.script[:] = [[("tool", "shell", {"command": "long" if "stop" in how else "nap 0.3"})], [("text", "One.")]]
            self.run_.send("Go"); self.wait("tool")
            self.run_.send("A"); self.run_.send("B")
            a = self.users()[-2]
            self.run_.revise(a, True)
            if "stop" in how:
                self.run_.stop()
            self.wait()
            self.assertEqual([u["state"] for u in self.items("user")[before + 1:]], ["waiting"] * 2, how)
            self.run_.unsend(a) if how == "take it back" else self.run_.revise(a, False, "A!" if how == "save" else None)
            self.wait()
            self.assertEqual([u["text"] for u in self.items("user")[before + 1:] if u["state"] == "sent"], there, how)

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

    def test_a_command_that_ran_out_of_memory(self):
        told = {"exit_code": 0, "output": "x", "omitted": 0, "timed_out": False, "cancelled": False, "container_stopped": False, "problems": [], "out_of_memory": "The container reached its limit."}
        with mock.patch.object(self.box, "run", lambda *a, **k: told):
            self.say("Go", [("tool", "shell", {"command": "x"})], [("text", "Oh")])
        self.assertEqual(self.items("tool")[-1]["out_of_memory"], "The container reached its limit.")
        self.assertIn("[The container reached its limit.]", json.dumps(self.body()["messages"][-1]))


class Subagents(Rare):
    """Those that are stopped or can't start, and what they bring back."""

    def test_message_to_one_that_is_stopped_while_it_starts(self):
        """The first time, and when it starts again after it was done."""
        self.claude.others["T1"] = [[("text", "ok")]]
        self.box.give_copy = lambda *a: time.sleep(.4); self.box.drop_files = lambda c: None; self.box.take_back = lambda *a: (None, [], [])
        self.say("Go", [("tool", "spawn_agent", {"task": "T1", "title": "T1", "access": "own"})], [("text", "ok")])
        m = next(iter(self.run_.team.members.values()))
        for what in "do it differently", "and once more":
            self.run_.team.halt(m)
            self.run_.team._message(m, what)
            self.until(lambda: what in json.dumps(self.claude.theirs) and m.state == "done")
            self.run_.team._message(m, "more")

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

    def test_error_button_after_results(self):
        self.claude.others["T1"] = [[("wait", .6), ("text", "One.")]]
        self.say("Go", [("tool", "spawn_agent", {"task": "T1", "title": "T1", "access": "none"})], [("error", 400, "invalid_request_error", "bad")])
        self.until(lambda: [e.get("retry") for e in self.items("error")] == [False])  # once the subagent has answered

    def test_what_a_subagent_changed_comes_back_whole(self):
        """The commands are the real ones, in folders instead of containers."""
        top = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, top)
        with open(top + "/docker", "w") as f:
            f.write('''#!/bin/bash
shift; while [[ $1 == -* ]]; do [ "$1" = -i ] || shift; shift; done
at=%s/$1; shift; cd "$at/workspace"
args=(); for a in "$@"; do [[ $a == *"$at"* ]] || { a="${a//\\/home\\/agent/$at/home}"; a="${a//\\/workspace/$at/workspace}"; a="${a//\\/tmp\\/.q/$at/home/.q}"; }; args+=("$a"); done
exec "${args[@]}"
''' % top)
        with open(top + "/tar", "w") as f:  # one that can't read this file. Root could
            f.write('#!/bin/sh\nPATH="${PATH#*:}"; tar "$@"; n=$?; [ "$1" = -cf ] && [ -e closed ] && echo "closed: Permission denied" >&2 && exit 2; exit $n\n')
        for path in "docker", "tar":
            os.chmod(top + "/" + path, 0o755)
        for path in "a/workspace", "a/home", "b/workspace", "b/home":
            os.makedirs(top + "/" + path)
        def write(path, text):
            with open(top + "/" + path, "w") as f:
                f.write(text)
        for name in "same", "with\nline  end", "gone", "old":
            write("a/workspace/" + name, "1")
        self.box.container = lambda cid: cid
        with mock.patch.dict(os.environ, {"PATH": top + ":" + os.environ["PATH"]}):
            write("a/workspace/closed", "1")
            self.box.give_copy("a", "b")  # the rest comes along
            os.remove(top + "/a/workspace/closed"); os.remove(top + "/b/workspace/closed")
            self.assertEqual(self.box.take_back("b", "a", "T"), (None, ['"closed"'], []))
            write("b/workspace/with\nline  end", "2"); write("b/workspace/new", "2")
            os.remove(top + "/b/workspace/gone")
            os.utime(top + "/b/workspace/old", (0, 0))
            for name in os.listdir(top + "/b/home"):  # as if the clock had been set back since then
                os.utime(top + "/b/home/" + name, (time.time() + 3600,) * 2)
            write("b/workspace/closed", "2")
            with self.assertRaisesRegex(SandboxError, "closed: Permission denied"):
                self.box.take_back("b", "a", "T")
            os.remove(top + "/b/workspace/closed")
            self.assertEqual(os.listdir(top + "/a/workspace/agents"), [])  # no half of it
            where, gone, _ = self.box.take_back("b", "a", "T")
            self.assertEqual((sorted(os.listdir(where)), gone), (["new", "old", "with\nline  end"], ['"gone"']))  # the other one was told already
            write("b/workspace/new", "3")
            where, gone, _ = self.box.take_back("b", "a", "T")
            self.assertEqual((where[-4:], os.listdir(where), gone), ("/T-2", ["new"], []))  # and nothing comes twice
            # One that began in an earlier version of Qubane, which left these two files
            os.remove(top + "/b/home/.qubane-listed")
            self.box._carry("b", "b", ["true"], ["find . ! -type d | LC_ALL=C sort > /home/agent/.qubane-files; touch /home/agent/.qubane-start"])
            began = os.stat(top + "/b/home/.qubane-start").st_mtime_ns
            self.until(lambda: (write("b/workspace/new", "4"), os.stat(top + "/b/workspace/new").st_ctime_ns > began)[1])
            os.remove(top + "/b/workspace/old")
            where, gone, _ = self.box.take_back("b", "a", "T")
            self.assertEqual((os.listdir(where), gone), (["new"], ['"old"']))
            self.assertEqual(self.box.take_back("b", "a", "T"), (None, [], []))
            for name in "listed", "start":
                os.remove(top + "/b/home/.qubane-" + name)
            where, gone, _ = self.box.take_back("b", "a", "T")
            self.assertEqual((sorted(os.listdir(where)), gone), (["new", "same", "with\nline  end"], None))  # nothing is known, so all of it
            m = mock.Mock(cid="b", title="T")
            os.remove(top + "/b/home/.qubane-listed")
            self.assertRegex(Team._take(mock.Mock(engine=self.engine, run=mock.Mock(cid="a")), m), "^It isn't known which files it made or changed, so all of its files are in /.*/T-5\\.$")


class Tasks(Rare):
    """Scheduled tasks when one fails, and when the clock changes."""

    def test_task_that_fails_in_the_summary(self):
        self.claude.usage = {"input_tokens": 900}
        self.say("Hi")
        self.settings.context_tokens = 1000
        tid = self.engine.schedule.make(self.cid, {"name": "Night", "prompt": "do it", "every": 5}, "you")["id"]
        self.claude.script[:] = [[("error", 429, "rate_limit_error", "limit")]]
        self.engine.schedule.look(time.time() + 301)
        self.wait()
        self.assertIn("ended with an error", self.engine.schedule.get(tid)["note"])

    def test_task_with_a_disk_error(self):
        tid = self.engine.schedule.make(self.cid, {"name": "a", "prompt": "p", "minutes": 1}, "you")["id"]
        with mock.patch.object(self.engine.store, "add_item", side_effect=sqlite3.OperationalError("disk full")):
            self.engine.schedule.look(time.time() + 61)
        self.assertIn("disk full", self.engine.schedule.get(tid)["note"])

    def test_pause_skips_a_run(self):
        tid = self.engine.schedule.make(self.cid, {"name": "a", "prompt": "p", "every": 1440}, "you")["id"]
        self.box.store.set_task(tid, next=time.time() + 3600)
        self.engine.schedule.edit(tid, {"paused": True})
        self.engine.schedule.edit(tid, {"paused": False})
        hours = (self.engine.schedule.get(tid)["next"] - time.time()) / 3600
        self.assertAlmostEqual(hours, 1, 1)

    def test_two_oclock_twice(self):
        os.environ["TZ"] = "Europe/Berlin"; time.tzset()
        try:
            t = S.moment("2027-10-31 00:30"); out = []
            for _ in range(4):
                t = S.next_cron("0 1,2 * * *", t); out.append(time.strftime("%d %H:%M %Z", time.localtime(t)))
            self.assertEqual(out, ["31 01:00 CEST", "31 02:00 CEST", "01 01:00 CET", "01 02:00 CET"])
            first = 1824940800  # 2027-10-31 02:00, summer time
            self.assertEqual(time.strftime("%d %H:%M %Z", time.localtime(first)), "31 02:00 CEST")
            for late in 0, 61, 3599:
                then = self.engine.schedule._after({"cron": "0 2 * * *", "every": None, "next": first}, first + late)
                self.assertEqual(time.strftime("%d %H:%M %Z", time.localtime(then)), "01 02:00 CET")
        finally:
            del os.environ["TZ"]; time.tzset()

    def test_tasks_after_the_clock_was_ahead(self):
        real, off, day, tasks = time.time, [0], 86400, self.engine.schedule
        with mock.patch("time.time", lambda: real() + off[0]):
            make = lambda name, **given: tasks.make(self.cid, dict(given, name=name, prompt="p"), "you")["id"]
            hourly, daily, later = make("a", every=60), make("b", cron="0 8 * * *"), make("c", every=60 * 24 * 9)
            planned = tasks.get(later)["next"]
            off[0] = 5 * day
            self.engine.tidy()
            tasks.look(time.time())
            self.wait()
            tasks.look(time.time())
            self.wait()
            during = make("d", every=60)
            self.assertGreater(tasks.get(hourly)["next"], real() + 4 * day)
            off[0] = 0
            self.engine.tidy()
        for tid, most in (hourly, 3600), (during, 3600), (daily, 25 * 3600):
            self.assertTrue(0 < tasks.get(tid)["next"] - real() <= most, tasks.get(tid))
        self.assertEqual(tasks.get(later)["next"], planned)  # it didn't run meanwhile


class Files(Rare):
    """Changes to folders, and lists of files."""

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

    def test_a_folder_where_you_have_a_file(self):
        real = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, real)
        with open(real + "/f", "w") as f:
            f.write("mine")
        dropped = self.layer(real, [self.entry("f", "folder"), self.entry("f/a"), self.entry("f/b"), self.entry("g")])
        r = self.box.review(self.cid, "docs")
        self.assertEqual([(c["path"], bool(c["problem"])) for c in r["changes"]], [("f/a", True), ("f/b", True), ("g", False)])
        self.assertIn("The file f is in the way", self.box.review_finish(self.cid, "docs", r["token"], [0], True)[0])
        dropped.clear()
        self.assertEqual(self.box.review_finish(self.cid, "docs", r["token"], [0], False), {0: None})  # but it can be taken back
        self.assertEqual([sorted(d["seen"]) for d in dropped if d and d["path"] == "f"], [["f", "f/a"]])  # and f/b stays
        with open(real + "/f") as f:
            self.assertEqual(f.read(), "mine")

    def test_what_a_deleted_link_and_folder_were(self):
        real = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, real)
        os.symlink("some/where", real + "/link"); os.mkdir(real + "/one"); open(real + "/one/a", "w").close(); os.mkfifo(real + "/pipe")
        self.layer(real, [self.entry(p, "gone") for p in ("link", "one", "pipe")])
        r = self.box.review(self.cid, "docs")
        self.assertEqual([self.box.review_difference(self.cid, "docs", r["token"], n)["note"] for n in range(3)], ["A link to some/where", "The folder and everything in it: 1 file.", "This isn't an ordinary file."])

    def test_reviewed_changes_in_a_folder_that_a_program_uses(self):
        real = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, real)
        entries = [self.entry("a")]
        dropped = self.layer(real, entries)
        self.box.store.set_drops(self.cid, "docs", [])
        self.box._root = lambda what, *a, **k: what != "detach"  # it's busy
        count = lambda: self.box.reviews.note(self.cid, self.box.store.folders(self.cid)[0])
        with mock.patch.multiple(self.box, _current=lambda cid: "running", _shared_now=lambda cid: {"docs": ["review", "linux", real]}):
            for apply in True, False:
                r = self.box.review(self.cid, "docs")
                self.assertEqual(self.box.review_finish(self.cid, "docs", r["token"], [0], apply), {0: None})
                self.assertEqual((dropped, count()), ([], 0))
                with open(real + "/a", "w") as f:
                    f.write("yours")
                self.assertEqual((count(), self.box.review(self.cid, "docs")["changes"]), (0, []))  # not the model's old one again
                entries[0] = dict(entries[0], stamp="newer %s" % apply)
                self.assertEqual([(c["path"], c["what"], c["conflict"]) for c in self.box.review(self.cid, "docs")["changes"]], [("a", "changed", True)])  # it hasn't seen yours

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

    def test_the_order_of_names(self):
        self.assertEqual(sorted(["b", "5²", "10", "9"], key=places.order), ["5²", "9", "10", "b"])

    def test_an_edit_keeps_windows_line_ends(self):
        self.box.files["/a"] = b"a\r\nb"
        self.engine.tools.run(self.cid, "edit", {"path": "/a", "old": "b", "new": "b\nc"}, None, threading.Event())
        self.assertEqual(self.box.files["/a"], b"a\r\nb\r\nc")


class Housekeeping(Rare):
    """Limits, deleting, and what the PC says."""

    def test_limits_that_suit_the_pc(self):
        from qubane import sandbox
        child = self.box.store.new_chat("Sub", parent=self.cid) if "parent" in self.box.store.new_chat.__code__.co_varnames else None
        for total, cores, chat, sub, browser, agents in ((3900, 2, (2925, 2), (1462, 1), "1462m", 2), (32000, 16, (8192, 4), (4096, 2), "3072m", 4), (2000, 1, (1500, 1), (750, 0.5), "1024m", 1)):
            with self.subTest(total), mock.patch.object(sandbox, "machine", return_value=(total, cores)):
                self.assertEqual((self.box.limits(self.cid), self.box.browser_memory(), sandbox.agents_at_once(self.settings)), (chat, browser, agents))
                if child:
                    self.assertEqual(self.box.limits(child), sub)
        with mock.patch.object(sandbox, "machine", return_value=(32000, 16)):
            self.engine.edit(self.cid, memory_gb=24, cpus=12)
            self.assertEqual(self.box.limits(self.cid), (24576, 12))
            self.engine.edit(self.cid, memory_gb=100, cpus=99)
            self.assertEqual(self.box.limits(self.cid), (32000, 16))
        self.settings.save({"memory_gb": 0, "agents_at_once": 0})
        for wrong in (0.2, -1, "8", True):
            self.assertRaises(SandboxError, self.engine.edit, self.cid, memory_gb=wrong)
            self.assertRaises(ValueError, self.settings.save, {"memory_gb": wrong})

    def test_the_size_of_one_workspace(self):
        """Subagents may get a copy of it, so theirs can be as large."""
        child, size = self.box.store.new_chat("Sub", parent=self.cid), lambda cid, which="workspace": self.box._disk_size(cid, which)
        usual = self.settings.workspace_mb
        self.assertEqual((size(self.cid), size(child)), (usual, usual))
        self.engine.edit(self.cid, workspace_gb=30)
        self.assertEqual((size(self.cid), size(child), size(self.cid, "archive"), self.engine.chat_info(self.box.chat(self.cid))["workspace_gb"]), (30720, 30720, self.settings.archive_mb, 30))
        for wrong in (0.6, 1025, -1, "30", True):
            self.assertRaises(SandboxError, self.engine.edit, self.cid, workspace_gb=wrong)
        self.assertRaises(SandboxError, self.engine.edit, child, workspace_gb=30)
        self.engine.edit(self.cid, workspace_gb=0)
        self.assertEqual(size(self.cid), usual)

    def test_the_switch_for_32_bit_programs(self):
        """The model hears of it, and a subagent goes along with its chat."""
        child = self.box.store.new_chat("Sub", parent=self.cid)
        self.box.set_bits32 = lambda cid, on: self.box.store.update(cid, bits32=int(on))
        with mock.patch("qubane.sandbox.BITS32", True):
            self.say("One", [("text", "ok")])
            self.assertNotIn("32-bit", json.dumps(self.claude.requests[-1]["body"]["messages"]))
            self.engine.edit(self.cid, bits32=True)
            self.assertTrue(self.box.bits32(child))
            self.assertRaises(SandboxError, self.engine.edit, child, bits32=False)
            self.say("Two", [("text", "ok")])
            self.assertIn("32-bit programs can run in your container now", json.dumps(self.claude.requests[-1]["body"]["messages"][-1]))
            self.engine.edit(self.cid, bits32=False)
            self.say("Three", [("text", "ok")])
            self.assertIn("32-bit programs can't run", json.dumps(self.claude.requests[-1]["body"]["messages"][-1]))

    def test_what_newer_linux_counts(self):
        """cgroup v2, which WSL has now. test_memory_that_runs_out in test_sandbox tries what this computer has."""
        place = "/sys/fs/cgroup/system.slice/docker-1.scope/"
        files = {"/proc/42/cgroup": "0::/system.slice/docker-1.scope\n", place + "memory.events": "low 0\nhigh 0\nmax 9\noom 1\noom_kill 1\noom_group_kill 0\n",
                 place + "memory.stat": "anon 5\ninactive_file 1048576\n", place + "memory.current": "3145728\n"}
        with mock.patch("qubane.sandbox.open", lambda path, *a, **k: io.StringIO(files[path]), create=True), mock.patch.object(self.box, "_docker", return_value=mock.Mock(stdout=b"42\n")):
            told = self.box._told_of_memory(self.cid)
            self.assertEqual((told, self.box.in_use(self.cid)), ({"used": 3145728, "cache": 1048576, "killed": 1, "limit": 1}, 2))
        self.assertIn("reached its limit", self.box._ran_out(self.cid, dict(told, limit=0), told))
        self.assertIn("This PC's Linux ran out of memory", self.box._ran_out(self.cid, told, told))

    def test_files_that_are_open_keep_the_subagents_too(self):
        store, did = self.box.store, []
        child, done = (store.new_chat("Part", parent=self.cid, mode="own") for _ in range(2))
        os.makedirs(self.box._dir(child))  # the files of the other one are gone already
        def root(what, cid, which="", busy_ok=False, timeout=0):
            did.append((what, cid))
            return not (what == "disk-down" and which == "workspace" and busy)
        with mock.patch.multiple(self.box, create=True, _root=root, _drop_image=lambda cid: None, _remove_container=lambda cid: did.append(("remove", cid))):
            busy = True
            with self.assertRaisesRegex(SandboxError, "open in another program"):
                Sandbox.delete(self.box, self.cid)
            self.assertTrue(store.chat(child) and {what for what, _ in did} == {"hub-down", "disk-down"}, did)
            busy = False
            self.box.delete = lambda *a, **k: Sandbox.delete(self.box, *a, **k)
            self.box.delete(self.cid)
        self.assertEqual((store.chat(child), store.chat(done), store.chat(self.cid)), (None, None, None))
        self.assertNotIn(done, {cid for _, cid in did})  # each step takes a moment, and a chat can have many of them
        self.assertLess(did.index(("purge", child)), did.index(("purge", self.cid)))

    def test_a_chat_that_can_only_be_deleted_in_part(self):
        """Windows that show a subagent hear that it's gone, also when its chat stays."""
        gone, stays = (self.box.store.new_chat("Part", parent=self.cid, mode="read") for _ in range(2))
        def delete(cid, keep_archive):
            self.box.store.delete_chat(gone)
            raise SandboxError("open in another program")
        with mock.patch.object(self.box, "delete", delete), self.engine.bus.listen() as heard:
            with self.assertRaisesRegex(SandboxError, "another program"):
                self.engine.delete(self.cid)
            events = [heard.get() for _ in range(heard.qsize())]
        self.assertEqual(([e["chat"] for e in events if e["type"] == "gone"], self.engine.runs.keys() & {gone, stays, self.cid}), ([gone], {stays, self.cid}))

    def test_what_sudo_says_each_time_is_not_in_the_log(self):
        said = lambda text: mock.patch("qubane.sandbox.subprocess.run", return_value=mock.Mock(returncode=0, stdout=b"", stderr=text.encode()))
        with said("sudo: unable to resolve host PC: Name or service not known\n"), self.assertNoLogs("qubane"):
            self.box._root("network-up")
        with said("sudo: unable to resolve host PC: Name or service not known\ntemp.img was not enlarged: busy\n"), self.assertLogs("qubane") as log:
            self.box._root("disk-up", self.cid, "temp", 64)
        self.assertEqual(log.output, ["WARNING:qubane:disk-up %s: temp.img was not enlarged: busy" % self.cid])

    def test_a_wrong_clock_deletes_nothing(self):
        real, off, day = time.time, [-400 * 86400], 86400
        old = self.box.store.new_chat("Old")
        self.box.store.update(old, state="ready", used=real() - 10 * day)
        with mock.patch("time.time", lambda: real() + off[0]):
            self.start_engine()
            store = self.box.store
            for name, stand_in in (("expire", lambda: Sandbox.expire(self.box)), ("_root", lambda *a, **k: None), ("_remove_container", lambda cid: None), ("_drop_image", lambda cid: None)):
                setattr(self.box, name, stand_in)
            untouched = self.engine.create()
            self.say("hi", [("text", "ok")])
            store.update(self.cid, state="ready")
            self.assertEqual(Sandbox.expire(self.box), [])  # it's earlier than the last use of a chat
            for off[0] in 0, 9 * 3600, 400 * day, 0:  # it's set right, the PC sleeps in WSL, and then it's wrong for a while
                self.engine.tidy()
                self.assertLess(abs(store.chat(self.cid)["used"] - time.time()), 60)
                self.assertEqual([store.chat(c)["state"] for c in (self.cid, old)], ["ready", "ready"])
                store.update(self.cid, used=time.time())
            self.assertLess(abs(store.chat(old)["used"] - real() + 10 * day), 60)  # that was with the right clock
            self.assertTrue(self.engine._unused(store.chat(untouched)))
            self.engine.tidy()
            off[0] = 5 * day
            self.engine.tidy()
            self.engine.tidy()
            self.assertEqual([store.chat(c)["state"] for c in (self.cid, old)], ["ready", "expired"])

    def test_a_chat_from_the_future_does_not_hold_up_the_others(self):
        """It was used while the clock was ahead. Its files stay, and the old ones of others go."""
        store, day = self.box.store, 86400
        old, ahead = store.new_chat("Old"), store.new_chat("Ahead")
        for cid, days in ((old, -20), (ahead, 400)):
            store.update(cid, state="ready", used=time.time() + days * day)
        with mock.patch.multiple(self.box, _root=lambda *a, **k: None, _remove_container=lambda cid: None, _drop_image=lambda cid: None):
            self.assertEqual(Sandbox.expire(self.box), [old])
        self.assertEqual(store.chat(ahead)["state"], "ready")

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
