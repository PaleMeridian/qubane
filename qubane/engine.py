"""Runs the chats. Each chat has at most one turn going, in a thread of its own. The page only watches.

Two records are kept: what the model was sent and answered ("sent", which never changes, so a request can be
repeated exactly), and what the page shows ("items")."""

import base64
import contextlib
import difflib
import hashlib
import itertools
import json
import logging
import os
import queue
import re
import secrets
import threading
import time

from . import tools as T
from .agents import Team
from .browser import Browsers
from .llm import EFFORTS, NO_REPLY, OFF, PASSING, ModelError, as_text, shorter, is_message, without_blocked
from .mcp import Servers
from .memory import Buckets
from .preview import kind_of
from .sandbox import SandboxError, gpu_here
from .schedule import Schedule, clock, span, when
from .skills import tidy

log = logging.getLogger("qubane")

SUMMARY = """Write a summary of this conversation. It will replace the conversation, and you will go on from it, so leave out nothing you need. Include:
- what the user wants, with their own words for requests and preferences that still count
- what was done and found out, with exact file paths, names, commands, numbers and decisions
- what the shared folders and the files in /workspace and /archive are for
- what is unfinished, and the very next step
Write only the summary."""
AFTER_SUMMARY = "The conversation so far was summarized to save space. The files are all still there. This is your summary:\n\n%s"
CAME_LAST, REPORTS = "This came last.", ("[The subagent ", "[About the subagent ", "[Your background command ", "[Qubane was closed while your background")
TITLE = "Give this chat a title of 2 to 6 words, in the language of the message. No quotes, no period. Reply with only the title."
REMINDERS = 5   # after this many in a row without a tool call in between, persistent mode gives up
MORE = "[The other agent says this now, while you are working. Take it into account right away, in your next step.]"
NOW = "[The user says this now, while you are working. Take it into account right away, in your next step.]"  # older Claude Code versions say: when you're done
BACK, FILES_STAY = "[The user went back to this point of the conversation", "what you changed then is still changed: files, memory, scheduled tasks, and what you did with MCP servers."
CHANGING = ("shell", "write", "edit", "install_packages", "spawn_agent", "memory", "schedule", "mcp")  # tools that can leave something behind
CUTS = 3        # how often Qubane goes on by itself when a reply reaches the output limit. Claude Code already did so 3 times each
NAPS = (15, 30, 60, 120, 300, 900)  # seconds between tries in persistent mode, when the model can't be reached. The last one again and again
APART = 2       # seconds between chats that go on by themselves when Qubane starts
CLOSED = "Qubane was closed while the model was working."
WRITING = "[Qubane was closed while you were writing, so your last message may be incomplete. It runs again now. Go on with the task.]"
SHOWN = 100000  # no more characters of one command's output than this go to the page while it runs


class Bus:
    """Passes everything that changes on to every open page, in order. Its lock guards all that pages can see."""

    def __init__(self):
        self.lock, self.seq, self.listeners = threading.RLock(), 0, set()

    def send(self, event):
        with self.lock:
            self.seq += 1
            event["seq"] = self.seq
            for q in list(self.listeners):
                try:
                    q.put_nowait(event)
                except queue.Full:  # a page that stopped reading: it notices the gap and loads everything again
                    self.listeners.discard(q)

    @contextlib.contextmanager
    def listen(self):
        q = queue.Queue(20000)
        with self.lock:
            self.listeners.add(q)
        try:
            yield q
        finally:
            with self.lock:
                self.listeners.discard(q)

    def hears(self, q):
        with self.lock:
            return q in self.listeners


class CutOff(Exception):
    """The reply reached the output limit. What was written is kept."""


class Stopped(Exception):
    pass


class Engine:
    def __init__(self, box, links):
        self.box, self.links, self.store, self.settings = box, links, box.store, box.settings
        self.bus, self.tools, self.runs = Bus(), T.Tools(box, links), {}
        links.on_change, links.on_spent, links.store = self.links_changed, self.tell_links, self.store
        links.on_signed = self.signed_in
        self.starting, self.closing = True, threading.Event()
        self.steady = time.time()  # since when the clock wasn't set
        self.began = time.clock_gettime(time.CLOCK_BOOTTIME)
        self.looked = self.steady, self.began
        self.browsers = Browsers(box)
        self.browsers.on_change = lambda cid: threading.Thread(target=self.changed, args=(cid,), daemon=True).start()  # it may come while a container is locked
        self.given = {}  # untouched chats, and when a tab got them
        self.skills, self.buckets, self.schedule = box.skills, Buckets(self.store), Schedule(self)
        self.servers = Servers(box, self.bus, self.settings.web_port)
        self.apps = self.terminals = self.desktop = None  # set by the server: web apps in containers that are open on the page, the user's terminals, and notices outside the page
        for item in self.store.held():  # its window is gone
            item["data"]["held"] = False
            self.store.save_item(item)
        if not self.settings.model and self.store.chats():  # 1.0.0 began with this one, without writing it down
            self.settings.save({"model": "claude-opus-5-6"})
        links.settle()
        chats, self.left, self.cut = self.store.chats(), [], []  # left: the chats that go on by themselves. cut: all that were at work
        for chat in chats:
            if not chat["model"] and chat["talked"] != chat["created"]:  # made in the terminal with 1.0.0
                self.store.update(chat["id"], model=links.full(chat["wrote"] or self.settings.model))
            if chat["working"]:
                self._recover(chat["id"])
        for chat in chats:
            if not chat["parent"] and self.goes_on(chat) and (self.run(chat["id"]).team.left or self.store.chat(chat["id"])["working"]):
                self.left.append(chat["id"])
        self.starting = False
        self._tidy()

    def _tidy(self):
        threading.Thread(target=self.links.tidy, args=(lambda session: self.store.chat(session.removeprefix("qubane-")),), daemon=True).start()

    def run(self, cid):
        with self.bus.lock:
            if cid not in self.runs:
                self.box.chat(cid)
                self.runs[cid] = Run(self, cid)
            return self.runs[cid]

    def _recover(self, cid):
        """Qubane was closed or crashed in the middle of a turn: leave everything so that it can go on."""
        self.cut.append(cid)
        run, chat = self.run(cid), self.store.chat(cid)
        open_calls, rows = run.calls_without_results(), self.store.sent(cid, chat["segment"])
        for item in self.store.items(cid):
            if item["data"].get("state") in ("running", "waiting", "writing") and item["kind"] != "user":
                item["data"]["state"] = "stopped"
                self.store.save_item(item)
        run.add_pending([{"type": "tool_result", "tool_use_id": c["id"], "is_error": True, "content": "Qubane was closed while this ran. Whether it finished is unknown."}
                         for c in open_calls])
        goes_on = self.goes_on(chat) and chat["working"] == 1
        self.store.update(cid, working=int(goes_on and not run.parent))
        if goes_on:
            self.store.add_item(cid, "notice", {"text": CLOSED + " The model goes on by itself now."})
            if not run.parent and not run._something() and rows and rows[-1]["role"] == "assistant":
                run.add_pending([{"type": "text", "text": WRITING, "wake": True}])
        else:
            self.store.add_item(cid, "error", {"text": CLOSED, "retry": not run.parent})
        if run.parent:  # its team brings back what it made, and then deletes its files, or lets it go on
            self.run(run.parent)

    def goes_on(self, chat):
        """Does this chat go on by itself after Qubane was closed? Only in persistent mode, and not when you stopped it. A subagent
        goes along with its chat."""
        top = self.store.chat(chat["parent"]) if chat["parent"] else chat
        return bool(top and top["persistent"] and not top["halted"] and not chat["halted"])

    def go_on(self):
        """Chats in persistent mode that were at work when Qubane was closed go on. One after the other, or all of them would ask
        their models and start their containers at once."""
        self.clear_up()
        for n, cid in enumerate(self.left):
            if n and self.closing.wait(APART):
                return
            try:
                if self.store.chat(cid):
                    self.run(cid).go_on()
            except Exception:
                log.exception("chat %s doesn't go on", cid)

    def clear_up(self):
        """After a crash, commands may still run, and what they changed in folders with review wasn't counted."""
        running = set()
        try:
            for chat in self.box.list():
                if chat["running"]:
                    running.add(chat["id"])
                    self.box.end_left(chat["id"], self.began)
        except Exception as e:  # such as Docker, which isn't there yet
            log.warning("commands that may still run: %s", e)
        for cid in running.union(self.cut):
            try:
                if any(f["level"] == "review" for f in self.store.folders(cid)):
                    self.run(cid).count_changes(self.box.note_changes(cid))
            except Exception as e:  # it was deleted meanwhile, for example
                log.warning("the changes of chat %s could not be counted: %s", cid, e)

    def close(self):
        """Qubane ends."""
        self.closing.set()
        runs = list(self.runs.values())
        for run in runs:
            run.team.close()  # so that no other one starts, and the model hears later that Qubane was closed
        for run in runs:  # all of them first, because the PC may not wait for long
            with contextlib.suppress(Exception):
                run.stop(closing=True)
        for run in runs:
            with contextlib.suppress(Exception):
                run.stop(wait=10, closing=True)
                for j in run.team.jobs.active():
                    j.over.wait(10)

    # ---------------------------------------------------------------- what pages see

    def chat_info(self, chat):
        s, cid = self.settings, chat["id"]
        run = self.runs.get(cid)
        return {"id": cid, "title": chat["title"], "parent": chat["parent"], "mode": chat["mode"], "talked": chat["talked"], "created": chat["created"], "state": run.state if run else "idle", "work": run.team.at_work() if run else [],
                "model": self.links.full(chat["model"] or s.model), "effort": chat["effort"] or s.effort,
                "tools_off": json.loads(chat["tools_off"]) if chat["tools_off"] else s.tools_off,
                "folders": [dict({k: f[k] for k in ("name", "kind", "level")}, path=self.box.real_path(f), changes=run.changes.get(f["name"], 0) if run else 0, gone=bool(run and (f["name"] in run.not_shared or f["name"] in run.shown_gone))) for f in self.store.folders(cid)],
                "persistent": bool(chat["persistent"]), "gpu": bool(chat["gpu"]), "memory_gb": chat["memory_gb"], "cpus": chat["cpus"], "workspace_gb": chat["workspace_gb"], "bits32": self.box.bits32(cid), "offline": self.box.offline(cid), "servers": list(json.loads(chat["servers"] or "{}")), "quiet": round(time.time() - run.since, 1) if run and run.state != "idle" else 0, "tokens": chat["tokens"], "browser": self.browsers.info(cid), "expired": chat["state"] == "expired",
                "memory": [b["id"] for b in self.buckets.of(cid)] if not chat["parent"] else [], "pinned": bool(chat["pinned"]), "place": chat["place"], "cost": round(self.store.cost(cid), 4), "unused": self._unused(chat)}

    def _unused(self, chat):
        """Nothing happened in it yet, so it can still be what "New chat" opens."""
        return not chat["titled"] and chat["title"] == "New chat" and chat["used"] == chat["created"] and chat["state"] == "new" and not chat["pinned"] and not chat["place"] \
            and not self.store.items(chat["id"]) and not self.store.folders(chat["id"]) and not any(chat["id"] in b["chats"] for b in self.store.buckets()) and not self.store.tasks(chat=chat["id"])

    def chats(self):
        with self.bus.lock:
            return {"seq": self.bus.seq, "places": self.store.places(), "tasks": self.schedule.shown(), "buckets": self.buckets.shown(), "skills": self.skills_shown(), "servers": self.servers.shown(), "chats": [self.chat_info(c) for c in self.store.chats() if not c["parent"]]}

    def snapshot(self, cid):
        run = self.run(cid)
        with self.bus.lock:
            live = {**run.live, **{j.item["id"]: j.item for j in run.team.jobs.active()}}
            items = [live.get(i["id"], i) for i in self.store.items(cid)]
            return {"seq": self.bus.seq, "chat": self.chat_info(self.box.chat(cid)), "items": items}

    def links_changed(self):
        """A connection was made or lost, or has other models. Chats in which nothing was ever sent go to one that is there. The
        others stay, because what you wrote for one service is nothing for another one that you didn't choose."""
        there = self.links.offered
        if there(self.settings.model):
            with self.bus.lock:  # so that none is sent anything meanwhile
                for chat in self.store.chats():
                    if chat["model"] and not chat["parent"] and chat["talked"] == chat["created"] and not there(chat["model"]) and not self.store.tasks(chat=chat["id"]):
                        self.store.update(chat["id"], model=self.settings.model)
                        self.changed(chat["id"])
        self.tell_links()
        with self.bus.lock:  # so that none is just about to rest
            for run in self.runs.values():  # the spending limit that it waits for may be another one now
                if run.state == "resting" and run.limited:
                    run.wake.set()

    def signed_in(self, name):
        """Chats in persistent mode that ended because this connection had no sign-in go on."""
        for chat in self.store.chats():
            if self.links.split(chat["model"] or self.settings.model)[0] == name:
                self._connected(chat)

    def _connected(self, chat):
        """The model of this chat can be asked now. In persistent mode it goes on if it ended because that wasn't so, unless something came after that."""
        if chat["persistent"] and not chat["parent"] and not chat["halted"]:
            last = next((i for i in reversed(self.store.items(chat["id"])) if i["data"].get("state") != "waiting"), None)
            if last and last["kind"] == "error" and last["data"].get("signed_out") and last["data"].get("retry"):
                with contextlib.suppress(SandboxError):  # it was deleted, or works already
                    self.run(chat["id"]).retry()

    def tell_links(self):
        with self.bus.lock:
            self.bus.send({"type": "links", "chat": None, "links": self.links.shown(), "models": self.links.models(), "chosen": self.links.chosen()})

    def images_changed(self):
        with self.bus.lock:
            self.bus.send({"type": "getting", "chat": None, "getting": self.box.images.shown()})

    def count(self, cid):
        """After something may have changed files in this chat's container."""
        self.run(cid).count_changes(self.box.note_changes(cid))

    def check_folders(self, cid):
        """Look whether the shared folders are still where they were, for showing it."""
        run, gone = self.run(cid), self.box.missing_folders(cid)
        with self.bus.lock:
            if set(gone) != set(run.shown_gone):
                run.shown_gone = gone
                self.changed(cid)

    def changed(self, cid):
        with self.bus.lock:
            chat = self.store.chat(cid)
            if chat:
                self.bus.send({"type": "chat", "chat": cid, "info": self.chat_info(chat)})

    # ---------------------------------------------------------------- changes from the page

    def create(self, reuse=False, have=""):
        """A new chat, with the model, effort and tools that are now set for new chats. reuse: take an untouched one if there
        is one, but not one that another tab may have open. have: the one this tab got last time."""
        with self.bus.lock:
            unused = [c["id"] for c in self.store.chats() if not c["parent"] and self._unused(c)] if reuse else []
            cid = have if have in unused else next((c for c in unused if time.time() - self.given.get(c, 0) > 43200), None)
            cid = cid or self.store.new_chat("New chat", titled=0)
            self.given[cid] = time.time()
            self.store.update(cid, persistent=0, offline=0, **self._for_new())
        self.changed(cid)
        return cid

    def _for_new(self):
        s = self.settings
        return {"model": s.model, "effort": s.effort, "tools_off": json.dumps(s.tools_off), "gpu": int(s.gpu), "servers": self.servers.new_chat()}

    @contextlib.contextmanager
    def new_defaults(self):
        """What is set for new chats changes in here. Untouched chats that are open take it over, except where you chose something else."""
        before = self._for_new()
        yield
        now = self._for_new()
        if now == before:
            return
        def each(name, chat):  # for tools and servers one by one
            was, new, has = (json.loads(v) for v in (before[name], now[name], chat[name] or "null"))
            if has is None:
                return now[name]
            kept = [k for k in has if k not in was or k in new] + [k for k in new if k not in has and k not in was]
            return json.dumps(kept if name == "tools_off" else {k: has.get(k, []) for k in kept})
        with self.bus.lock:
            for chat in self.store.chats():
                if not chat["parent"] and self._unused(chat):
                    self.store.update(chat["id"], tools_off=each("tools_off", chat), servers=each("servers", chat), **{k: now[k] for k in ("model", "effort", "gpu") if chat[k] == before[k]})
                    self.changed(chat["id"])

    def copy_chat(self, cid, name):
        """A new chat for one run of a scheduled task, set up like the chat the task belongs to. They share a folder on the page."""
        old = self.box.chat(cid)
        with self.bus.lock:
            place = next((p["id"] for p in self.store.places() if p["name"] == " ".join(name.split())[:60].strip()), None) or self.set_place(name)
            new = self.store.new_chat("%s, %s" % (name, time.strftime("%d %b %H:%M").lstrip("0")), titled=1)
            self.store.update(new, model=old["model"], effort=old["effort"], tools_off=old["tools_off"], gpu=old["gpu"], memory_gb=old["memory_gb"], cpus=old["cpus"], workspace_gb=old["workspace_gb"], bits32=old["bits32"], offline=old["offline"], servers=json.dumps({k: [] for k in json.loads(old["servers"] or "{}")}), place=place, talked=time.time())  # it's about to begin
            for f in self.store.folders(cid):
                self.store.add_folder(new, f["name"], f["kind"], f["path"], f["level"])
        self.changed(new)
        return new

    def _gone(self, chats):
        with self.bus.lock:
            for c in chats:
                self.runs.pop(c, None)
                self.bus.send({"type": "gone", "chat": c})

    def delete(self, cid, keep_archive=True):
        place, chats = self.box.chat(cid)["place"], [cid]
        try:
            for c in chats:
                self.run(c).team.close()
                self.run(c).stop(wait=20)
                if self.apps:
                    self.apps.close(c)
                if self.terminals:
                    self.terminals.close(c)
                self.browsers.close(c)
                self.servers.shut(cid=c)
                if c == cid:
                    chats += self.store.children(cid)  # only now, because no more of them can start
            kept = self.box.delete(cid, keep_archive)  # with its subagents, when nothing holds it up any more
        except BaseException:  # such as files that are open elsewhere: the chat stays
            self._gone([c for c in chats if not self.store.chat(c)])  # some subagents may have been deleted by then
            for c in chats:
                if self.store.chat(c):
                    self.run(c).team.settle()
            raise
        self._left(place)
        self._tidy()
        with self.bus.lock:
            self._gone(chats)
            self.memory_changed()
            self.schedule.changed()
        return kept

    def edit(self, cid, **changes):
        self.box.chat(cid)
        values = {}
        if "title" in changes:
            values.update(title=" ".join(str(changes["title"]).split())[:120] or "New chat", titled=1)
        if "model" in changes:
            if not re.fullmatch(r"[\w.:@+\[\]/-]{1,150}", str(changes["model"])):
                raise SandboxError("That isn't a model name.")
            values["model"] = changes["model"]
        if "effort" in changes:
            if changes["effort"] not in (OFF, *EFFORTS):
                raise SandboxError("That isn't an effort level.")
            values["effort"] = changes["effort"]
        if "pinned" in changes:
            values["pinned"] = int(bool(changes["pinned"]))
        if "place" in changes:
            if changes["place"] and not any(p["id"] == changes["place"] for p in self.store.places()):
                raise SandboxError("That folder isn't there any more.")
            values["place"] = changes["place"] or ""
        if "tools_off" in changes:
            values["tools_off"] = json.dumps(sorted(set(changes["tools_off"]) & set(T.NAMES)))
        if "gpu" in changes and bool(changes["gpu"]) != bool(self.box.chat(cid)["gpu"]):
            self._set_container(cid, self.box.set_gpu, bool(changes["gpu"]))
        if "bits32" in changes and bool(changes["bits32"]) != self.box.bits32(cid):
            if self.box.chat(cid)["parent"]:
                raise SandboxError("A subagent goes along with its chat.")
            self._set_container(cid, self.box.set_bits32, bool(changes["bits32"]))
        if "offline" in changes and bool(changes["offline"]) != self.box.offline(cid):
            if self.box.chat(cid)["parent"]:
                raise SandboxError("A subagent goes along with its chat.")
            try:
                self.box.set_offline(cid, bool(changes["offline"]))
            finally:
                if changes["offline"] and self.apps:
                    self.apps.close(cid)
                for c in [cid] + self.store.children(cid):
                    self.changed(c)
        limits = {name: changes[name] for name in ("memory_gb", "cpus", "workspace_gb") if name in changes}
        if limits:
            if self.box.chat(cid)["parent"]:
                raise SandboxError("A subagent goes along with its chat.")
            if not all(type(v) in (int, float) and (v == 0 or 0.5 <= v <= 100000) for v in limits.values()):
                raise SandboxError("The memory and the cores must be numbers of at least 0.5.")
            if limits.get("workspace_gb") and not 1 <= limits["workspace_gb"] <= 1024:
                raise SandboxError("The workspace can have 1 to 1024 GB.")
            self.store.update(cid, **limits)
            with contextlib.suppress(SandboxError):  # then the next start does it
                self.box.fit(cid)
        with self.bus.lock:
            if "persistent" in changes and bool(changes["persistent"]) != bool(self.box.chat(cid)["persistent"]):
                values["persistent"] = int(bool(changes["persistent"]))
            before, had = self.box.chat(cid)["place"], self.links.link(self.box.chat(cid)["model"] or self.settings.model)
            if self.box.chat(cid)["pinned"] and "pinned" in values and not values["pinned"]:
                values["used"] = time.time()  # the days until its files are deleted start now, else that could happen within the hour
            self.store.update(cid, **values)
            self.changed(cid)
            if values.get("place", before) != before:
                self._left(before)
            if "persistent" in values or "model" in values:  # one that waits for the next try has nothing to wait for any more
                for c in {cid, *self.store.children(cid)} & self.runs.keys():
                    self.runs[c].wake.set()
            link = "model" in values and self.links.link(values["model"])
            if link and link is not had and link.connected():  # another model of the same connection doesn't help
                self._connected(self.box.chat(cid))

    def _set_container(self, cid, switch, on):
        """This makes the container anew, so nothing may be running in it."""
        if self.run(cid).state != "idle" or self.run(cid).team.active() or self.run(cid).team.jobs.active():
            raise SandboxError("The model, a subagent or a background command is working in this chat's container, which has to be made again for this. Wait until it's done, or press stop.")
        if self.terminals:
            self.terminals.close(cid)
        switch(cid, on)

    # -- folders for chats. They only exist on the page.

    def _places(self):
        with self.bus.lock:
            self.bus.send({"type": "places", "chat": None, "places": self.store.places()})

    def _left(self, pid):
        """A chat left this folder. The last one takes it along."""
        if pid and self.store.delete_place(pid, only_empty=True):
            self._places()

    def set_place(self, name, pid=None):
        name = " ".join(str(name or "").split())[:60].strip()
        if not name:
            raise SandboxError("The folder needs a name.")
        with self.bus.lock:
            if pid and not any(p["id"] == pid for p in self.store.places()):
                raise SandboxError("That folder isn't there any more.")
            pid = pid or secrets.token_hex(4)
            self.store.set_place(pid, name)
            self._places()
        return pid

    def delete_place(self, pid):
        with self.bus.lock:
            inside = [c["id"] for c in self.store.chats() if c["place"] == pid]
            self.store.delete_place(pid)
            for cid in inside:
                self.changed(cid)
            self._places()

    def prompt(self, cid):
        """Everything the model is told that you didn't write: the instructions, the tools, the notes in this chat, and what is sent at certain moments."""
        run = self.run(cid)
        request, chat = run._request([]), run.chat()
        link, yours = self.links.link(request["model"]), {i["data"].get("text") for i in self.store.items(cid) if i["kind"] == "user"}
        said = [b["text"] for r in self.store.sent(cid, chat["segment"]) if r["role"] == "user" for b in r["content"] if b["type"] == "text" and b["text"] not in yours]
        moments = [("For the title of a new chat", TITLE)] * (self.settings.title_model != "none") + [("When a web page is read to answer a question", T.pages.PROMPT)] * bool(self.settings.web_answers) + [
            ("When the chat is summarized", SUMMARY), ("When its reply reached the output limit", T.CUT_OFF), ("When it stops too early in persistent mode", T.GO_ON), ("When it calls finish", T.SURE), ("When it calls finish again", T.LAST)]
        return {"system": link.system(request) if link else request["system"], "notes": list(dict.fromkeys(said)), "moments": [{"when": w, "text": t} for w, t in moments],
                "tools": [{"label": T.LABELS.get(t["name"], t["name"]), "name": t["name"], "text": t["description"], "inputs": [{"name": k, "text": v["description"]} for k, v in t["input_schema"]["properties"].items() if v.get("description")]} for t in request["tools"]]}

    # -- skills and memory

    def skills_shown(self):
        return [dict({k: s[k] for k in ("name", "about", "auto")}, files=len(self.skills.files(s["name"]))) for s in self.skills.all()]

    def skills_changed(self):
        """Every chat that has a container sees the new state at once. The model hears about it with the next message."""
        for chat in self.store.chats():
            if not chat["parent"] and os.path.isdir(self.skills.folder(chat["id"])):
                with contextlib.suppress(OSError):
                    self.skills.lend(chat["id"])
        with self.bus.lock:
            self.bus.send({"type": "skills", "chat": None, "skills": self.skills_shown()})

    def add_proposed(self, cid, n, replace=False):
        """You accept a skill that the model wrote."""
        run = self.run(cid)
        item = next((i for i in self.store.items(cid) if i["id"] == n and i["data"].get("proposed")), None)
        if not item:
            raise SandboxError("That proposal isn't there any more.")
        try:
            with open(self._proposal(cid, item["data"]["proposed"]["file"]), encoding="utf-8") as f:
                files = {p: (base64.b64decode(d), runs) for p, (d, runs) in json.load(f).items()}
        except (OSError, ValueError):
            raise SandboxError("The files of that proposal aren't there any more. Ask the model to propose it again.")
        if self.skills.look(files)[0] != item["data"]["proposed"]["names"]:
            raise SandboxError("The files of that proposal aren't what you were shown. Ask the model to propose it again.")
        names = self.skills.add(files, replace)
        self.skills_changed()
        with self.bus.lock:
            item = run.live.get(n, item)
            run.change(item, proposed=dict(item["data"]["proposed"], added=True))
        run.note("[The user added your skill %s.]" % ", ".join(names))
        return names

    def _proposal(self, cid, name):
        return os.path.join(self.box._dir(cid), "proposed-%s.json" % name)

    def memory_changed(self, *cids):
        with self.bus.lock:
            self.bus.send({"type": "buckets", "chat": None, "buckets": self.buckets.shown()})
            for cid in cids:
                if cid:
                    self.changed(cid)

    def connect_memory(self, cid, bid, on):
        if self.box.chat(cid)["parent"]:
            raise SandboxError("Subagents don't use memory.")
        self.buckets.connect(cid, bid, on)
        self.memory_changed(cid)

    # -- files you change on the page

    def _shared_as(self, cid, path):
        """The access to the shared folder a file is in. None when it's elsewhere, "" when that folder isn't shared."""
        name = re.match(r"/shared/([^/]+)/", path)
        return name and next((f["level"] for f in self.store.folders(cid) if f["name"] == name.group(1)), "")

    def read_file(self, cid, path):
        """A file for the page. When it's gone, you're told so in plain words."""
        try:
            return self.box.read_file(cid, path, most_mb=100)
        except SandboxError as e:
            if not str(e).endswith("No such file or directory"):
                raise
            raise SandboxError("Its folder isn't shared with this chat any more." if self._shared_as(cid, path) == "" else "The file was renamed, moved or deleted.")

    def write_file(self, cid, path, data, before):
        """Save what you changed in the panel, unless the file has changed since you opened it. before: the hash of what
        you had. The model hears about it with your next message."""
        run = self.run(cid)
        with run.writing:
            now = self.read_file(run.where, path)
            if self._shared_as(run.where, path) == "read":
                raise SandboxError("Its folder is read-only in this chat now.")
            if hashlib.sha256(now).hexdigest() != before:
                return None
            self.box.write_file(run.where, path, data)
            run.tell_edit(path, now, data)
        self.count(run.where)
        after = hashlib.sha256(data).hexdigest()
        self.bus.send({"type": "files", "chat": cid, "path": path, "now": after})  # for other windows that show it
        return after

    def add_folder(self, cid, path, level, name=None, confirmed=False, seen=None):
        f = self.box.add_folder(cid, path, level, name, confirmed=confirmed, seen=seen)
        self.run(cid).note("[The user shared %s with you as %s, %s.]" % (f["path"], f["where"], ACCESS[level]))
        self.changed(cid)
        return f

    def set_level(self, cid, name, level, confirmed=False):
        try:
            result = self.box.set_level(cid, name, level, confirmed)
        finally:
            self.run(cid).count_changes()
            self.changed(cid)
            self.bus.send({"type": "files", "chat": cid})  # without a review, what the model had changed is gone
        self.run(cid).note("[The user changed /shared/%s. It is now %s.]" % (name, ACCESS[level]))
        return result

    def finish_review(self, cid, name, token, ids, apply):
        """Apply or take back what the user picked, and tell the model."""
        paths = {c["id"]: c["from"] + " renamed to " + c["path"] if c["what"] == "renamed" else c["path"] for c in self.box.reviews._load(cid, name, token)[1]["changes"]} if ids else {}
        results = self.box.review_finish(cid, name, token, ids, apply)
        done = [paths[n] for n, wrong in results.items() if wrong is None]
        if done:
            some = ", ".join(map(named, done[:30])) + (" and %d more" % (len(done) - 30) if len(done) > 30 else "")
            self.run(cid).note("[The user %s in /shared/%s: %s.]" % ("approved these changes of yours, and they are in the real folder now," if apply else "rejected these changes of yours, and they are undone,", name, some))
        self.run(cid).count_changes()
        self.changed(cid)
        self.bus.send({"type": "files", "chat": cid})
        return results

    def remove_folder(self, cid, name, confirmed=False):
        try:
            result = self.box.remove_folder(cid, name, confirmed)
        finally:
            self.changed(cid)
        self.run(cid).note("[The user stopped sharing /shared/%s.]" % name)
        return result

    # ---------------------------------------------------------------- the browser

    def open_browser(self, cid):
        run = self.run(cid)
        if run.mode == "none":
            raise SandboxError("This subagent has no container, so it has no browser.")
        if run.parent and run.state == "idle":
            raise SandboxError("This subagent is done, so its browser is gone.")
        self.browsers.start(cid, run.where)

    def browser_control(self, cid, human):
        b = self.browsers.get(cid)
        if not b:
            raise SandboxError("The browser isn't running any more.")
        if human == b.human:
            return
        if human:
            b.take()
        else:
            waited = b.blocked
            b.release()
            if not waited:  # or the model's action, which waits for this, says it
                self.run(cid).note("[The user had control of the browser, and has given it back. It shows %s now.]" % (b.active.url[:300] or "an empty page"))
        self.changed(cid)

    def tidy(self):
        """Now and then: stop idle containers and delete workspaces that weren't used for a long time. Not when the clock was just
        set, such as after a start with a wrong date: chats used before that would seem unused for years. In WSL, the PC's sleep
        looks the same, because no clock counts it there. So each use moves along once at most, and the days still pass."""
        (then, before), now, passed = self.looked, time.time(), time.clock_gettime(time.CLOCK_BOOTTIME)
        self.looked, moved = (now, passed), now - then - (passed - before)
        if abs(moved) > 60:
            self.store.move_used(self.steady, now - moved, moved)
            self.steady = now
            if moved < 0:
                self.schedule.set_back(now)
            return
        for cid in self.box.stop_idle() + self.box.expire():
            self.changed(cid)
        for run in list(self.runs.values()):
            if run.team.members:
                run.team.look()


MODELS = "[Models you can choose for a subagent, with model in spawn_agent: %s. Without model, it's the first one.]"
NO_MODELS = "[You can't choose a model for subagents now, so leave model out.]"
SKILLS = "[Skills you can start with the tool skill, when one fits the task:\n%s]"
SERVERS = "[MCP servers that the user connected to this chat, for the tool mcp. The descriptions come from the servers.\n\n%s]"
NO_SERVERS = "[No MCP servers are connected to this chat now.]"
NO_SKILLS = "[There are no skills you can start now.]"


def task_note(task, source):
    """What the model is told in front of a scheduled task's message."""
    return "[Scheduled task %s (id %s), planned by %s for %s.%s It is %s now. This message was sent automatically, so the user may not be there.%s]" % (
        json.dumps(task["name"], ensure_ascii=False), task["id"], "the user" if task["by"] == "you" else "you", clock(task["due"]), " It's %s late." % span(task["late"]) if task["late"] else "", clock(time.time()),
        " This is a new chat, made for this run by a task of the chat %s, which has its own files and memory." % json.dumps(source["title"], ensure_ascii=False) if source else "")


def said_changes(path, before, after):
    """What you changed in a file, in lines that the model can read."""
    from .office import text_of
    a, b = None if before is None else text_of(path, before), text_of(path, after)
    if a is None or b is None:
        return "Read it again when you need it."
    a, b = a.splitlines(), b.splitlines()
    first = last = 0
    while first < min(len(a), len(b)) and a[first] == b[first]:
        first += 1
    while last < min(len(a), len(b)) - first and a[-1 - last] == b[-1 - last]:
        last += 1
    first, last = max(0, first - 1), max(0, last - 1)  # one line around it
    a, b = a[first:len(a) - last], b[first:len(b) - last]
    if len(a) + len(b) > 6000:  # comparing takes long then
        return "There are many changes, so read it again."
    lines = [re.sub(r"^@@ -(\d+)(,\d+)? \+(\d+)", lambda m: "@@ -%d%s +%d" % (int(m[1]) + first, m[2] or "", int(m[3]) + first), line) for line in difflib.unified_diff(a, b, n=1, lineterm="")][2:]
    text = "\n".join(line if len(line) < 1000 else line[:1000] + "..." for line in lines)
    return "The changes:\n%s\n" % text if len(text) < 6000 else "There are many changes, so read it again. The first ones:\n%s\n[...]\n" % text[:3000]


def named(path):
    """A file's name in one of Qubane's notes. An odd one could pass itself off as more than a name."""
    return path if not re.search(r"[\x00-\x1f\x7f\u2028\u2029\[\]]", path) else json.dumps(path)


ACCESS = {"read": "read-only", "write": "writable", "review": "writable for you, with review: your changes stay in a layer of your own until the user approves them, and changes inside .git always stay there"}

def why_blocked(reason):
    """reason: Anthropic's stop_details, or what the service said. Claude Code adds hints for its own window."""
    if isinstance(reason, dict):
        kind, text = reason.get("category") or "", reason.get("explanation") or ""
    else:
        text = re.sub(r"^API Error: (\d+ )?", "", reason or "")
        kind = re.search(r"\s*Details: `?\[(\w+)\]`?", text)
        text, kind = text.replace(kind.group(0), "") if kind else text, kind.group(1) if kind else ""
        text = " ".join(s for s in re.split(r"(?<=[.!?])\s+", text) if not re.search(r"\besc\b|new session|(^|\s)/\w+\b(?!/)", s, re.I))
    text = " ".join(str(text).split())
    return (" (%s)." % str(kind).replace("_", " ") if kind else ".") + (" " + text + "." * (text[-1] not in ".!?") if text else "")


class Run:
    """One chat's turns."""

    def __init__(self, engine, cid):
        self.engine, self.cid = engine, cid
        chat = engine.store.chat(cid)
        self.parent, self.mode = chat["parent"], chat["mode"]
        self.where = self.parent if self.mode == "shared" else cid  # whose container the tools use
        self.store, self.bus, self.box, self.settings, self.links = engine.store, engine.bus, engine.box, engine.settings, engine.links
        self.state = "idle"          # idle, thinking (the model is working), tool, waiting (for the user), resting (until the next try), stopping
        self.live, self.saved_at = {}, {}
        self.thread, self.cancel, self.hurry = None, threading.Event(), False
        self.replies = self.reminders = self.cuts = 0
        self.push = False            # "send now": waiting messages go along whatever the setting says
        self.refused = False         # the service stopped the last reply
        self.nap, self.why = None, ""  # the notice about the next try, and what went wrong
        self.resting = None          # which rest it is in
        self.close = None            # cuts the connection of the reply being read
        self.asking = ""             # the model it comes from
        self.wake = threading.Event()  # ends a rest
        self.question = None         # (item, event, answer) while a folder request is open
        self.not_shared = {}         # folders on the list that could not be shared at the last tool call, and why
        self.changes = {}            # for "review changes": how many files wait for the user's approval
        self.count_changes()
        self.shown_gone = {}         # the same, as seen when the page last asked
        self.since = time.time()     # when the model last wrote something or began
        self.writing = threading.Lock()  # while you save a file on the page
        self.told = threading.Event()  # set when the other side has dealt with a stop
        self.told.set()
        self.halted = bool(chat["halted"])  # you pressed stop, so results of subagents wait for your next message
        self.closing = False         # it was stopped because Qubane ends. When it starts again, the chat goes on or says so
        self.limited = False         # it waits for a spending limit
        self.summing = None          # the summary that didn't work at the last try
        self.tried = set()           # the messages that were already waiting then
        self.task = None             # the scheduled task that this turn does
        self.too_long = False        # the chat's model said that the chat doesn't fit
        self.team = Team(self)

    # ---------------------------------------------------------------- items

    def add(self, kind, **data):
        with self.bus.lock:
            item = self.store.add_item(self.cid, kind, data)
            self.live[item["id"]] = item
            self.bus.send({"type": "item", "chat": self.cid, "item": json.loads(json.dumps(item))})
        return item

    def change(self, item, **data):
        with self.bus.lock:
            item["data"].update(data)
            self.store.save_item(item)
            self.saved_at.pop(item["id"], None)
            self.bus.send({"type": "item", "chat": self.cid, "item": json.loads(json.dumps(item))})

    def append(self, item, text, field="text"):
        with self.bus.lock:
            item["data"][field] = item["data"].get(field, "") + text
            now = time.monotonic()
            if now - self.saved_at.get(item["id"], 0) > 1:
                self.store.save_item(item)
                self.saved_at[item["id"]] = now
            self.bus.send({"type": "add", "chat": self.cid, "id": item["id"], "field": field, "text": text})

    def set_state(self, state):
        with self.bus.lock:
            if self.state != state and not (self.state == "stopping" and self.cancel.is_set()):
                self.state, self.since = state, time.time()
                self.engine.changed(self.cid)

    # ---------------------------------------------------------------- what goes out with the next message

    def pending(self):
        return json.loads(self.store.chat(self.cid)["pending"])

    def add_pending(self, blocks):
        if blocks:
            with self.bus.lock:
                self.store.update(self.cid, pending=json.dumps(self.pending() + blocks))

    def note(self, text):
        """Something the model should know, but that needs no answer of its own."""
        with self.bus.lock:
            if self.chat()["segment"] or self.store.sent(self.cid, self.chat()["segment"]) or self.state != "idle":  # a first message lists the folders anyway
                self.add_pending([{"type": "text", "text": text}])

    def count_changes(self, now=None):
        found = {f["name"]: len(self.store.base(self.cid, f["name"])) for f in self.store.folders(self.cid) if f["level"] == "review"} if now is None else now
        with self.bus.lock:
            if found != self.changes:
                self.changes = found
                self.engine.changed(self.cid)

    def tell_edit(self, path, before, after):
        """You changed a file on the page. Several changes of one file become one note, against what the model last had."""
        for _ in range(5):
            old = next((b for b in self.pending() if b.get("edited") == path), None)
            first = before if not old else base64.b64decode(old["was"]) if old["was"] else None
            said = "[The user edited %s. %s]" % (named(path), said_changes(path, first, after)) if first != after else None  # not with the lock held: it can take a while
            with self.bus.lock:
                pending = self.pending()
                if next((b for b in pending if b.get("edited") == path), None) != old:  # The model was told just now
                    continue
                at = pending.index(old) if old else len(pending)
                pending[at:at + 1] = [{"type": "text", "text": said, "edited": path, "was": base64.b64encode(first).decode() if first is not None and len(first) < 5 << 20 else ""}] if said else []
                return self.store.update(self.cid, pending=json.dumps(pending))

    def agent_models(self, info):
        """The models that subagents of this chat may use. The first is the default."""
        return list(dict.fromkeys(self.links.full(m) if m else info["model"] for m in self.settings.agent_models))

    def _known(self, rows):
        """The texts in which the model hears about memory, skills and models: what stands in messages, and the answers of the tool
        memory. Not those of other tools, because a file or a web page can say anything."""
        own = {b["id"] for r in rows if r["role"] == "assistant" for b in r["content"] if b["type"] == "tool_use" and b["name"].endswith("memory")}
        for r in rows:
            for b in r["content"] if r["role"] == "user" else ():
                if b["type"] == "text":
                    yield b["text"]
                elif b["type"] == "tool_result" and b["tool_use_id"] in own and isinstance(b["content"], str):
                    yield b["content"]

    def _modes(self, chat, rows):
        """Notes on what the model doesn't know yet, or no longer: how these are now, when the conversation it has says something else."""
        out = []
        for on, yes, no in ((bool(chat["persistent"]) and not self.parent, T.PERSISTENT, T.NOT_PERSISTENT),
                            (bool(chat["gpu"]) and gpu_here() and self.mode not in ("none", "shared"), T.GPU, T.NO_GPU),
                            (self.mode not in ("none", "shared") and self.box.bits32(self.cid), T.BITS32, T.NO_BITS32),
                            (self.box.offline(self.cid), T.OFFLINE, T.ONLINE)):
            told = [T.says(b["text"], yes, no) == yes for r in rows if r["role"] == "user" for b in r["content"] if b["type"] == "text" and T.says(b["text"], yes, no)]
            if on != (told[-1] if told else False):
                out.append({"type": "text", "text": yes if on else no})
        off, texts = self._off(self.engine.chat_info(chat)), list(self._known(rows + [{"role": "user", "content": self.pending()}]))
        listed = None if "skill" in off else self.engine.skills.listed()
        now = SKILLS % listed if listed else NO_SKILLS
        told = [t for t in texts if t.startswith(SKILLS.split("%s")[0]) or t == NO_SKILLS]
        if now != (told[-1] if told else NO_SKILLS):
            out.append({"type": "text", "text": now})
        listed = None if "mcp" in off else self.engine.servers.described(self.store.chat(self.parent or self.cid), self.mode != "none")
        now = SERVERS % listed if listed else NO_SERVERS
        told = [t for t in texts if t.startswith(SERVERS.split("%s")[0]) or t == NO_SERVERS]
        if now != (told[-1] if told else NO_SERVERS):
            out.append({"type": "text", "text": now})
        models = [] if self.parent or "spawn_agent" in off else self.agent_models(self.engine.chat_info(chat))
        now = MODELS % ", ".join(models) if len(models) > 1 else NO_MODELS
        told = [t for t in texts if t.startswith(MODELS.split("%s")[0]) or t == NO_MODELS]
        if now != (told[-1] if told else NO_MODELS):
            out.append({"type": "text", "text": now})
        return out + [{"type": "text", "text": t} for t in self.engine.buckets.news(None if self.parent or "memory" in off else self.cid, texts)]

    def chat(self):
        return self.box.chat(self.cid)

    def calls_without_results(self):
        rows = self.store.sent(self.cid, self.chat()["segment"])
        if not rows or rows[-1]["role"] != "assistant":
            return []
        have = {b.get("tool_use_id") for b in self.pending()}
        return [b for b in rows[-1]["content"] if b["type"] == "tool_use" and b["id"] not in have]

    # ---------------------------------------------------------------- from the page

    def send(self, text, images=(), files=(), now=False, task=None):
        """task: this message comes from a scheduled task."""
        text = text.strip()
        if not text and not images and not files:
            raise SandboxError("The message is empty.")
        with self.bus.lock:
            self.engine.box.chat(self.cid)  # it says so when another window has just deleted it
            if self.question and not task:  # you'd rather say something else. To a request, that counts as a no
                self.question[2].update(ignored=True)
                self.push = True  # it goes along at once, whatever the setting says
                self.question[1].set()
            self.add("user", text=text, images=list(images), files=list(files), state="waiting", **({"task": task} if task else {}))
            if self.state == "idle":
                self._start()
                return
            self.wake.set()
            if self.state == "stopping":  # what was stopped ends, and then this message is next
                self.hurry = True
                self._halt(False)
        if now:
            self.send_now()

    def send_now(self):
        """Don't wait for the running tool or reply: stop it, and go on with the waiting message."""
        with self.bus.lock:
            if self.state == "idle":
                if self._waiting():
                    self._start()
                return
            self.hurry = True
            self._halt(False)
            if self.state != "stopping":
                self._stop()

    def _waiting(self):
        """The messages that can go out. One that the user is changing holds up those after it, so they keep their order."""
        waiting = [self.live.get(i["id"], i) for i in self.store.items(self.cid) if i["kind"] == "user" and i["data"].get("state") == "waiting"]
        return list(itertools.takewhile(lambda i: not i["data"].get("held"), waiting))

    def revise(self, n, held, text=None):
        """Change a message that wasn't sent yet. held: the user is still at it, so it stays here."""
        with self.bus.lock:
            item = next((self.live.get(i["id"], i) for i in self.store.items(self.cid) if i["id"] == n and i["kind"] == "user" and i["data"].get("state") == "waiting"), None)
            if not item:
                raise SandboxError("That message was already sent.")
            if text is not None:
                if not text.strip() and not item["data"].get("images") and not item["data"].get("files"):
                    raise SandboxError("The message is empty.")
                self.change(item, text=text.strip())
            self.change(item, held=held)
            if not held:
                self._let_go(text is not None)

    def _let_go(self, saved=False):
        """A message that held up others doesn't any more, so all that wait go out. In a chat that you stopped only when you saved it."""
        if self._waiting() and (saved or not self.halted):
            if self.state == "idle":
                self._start()
            self.wake.set()

    def unsend(self, n):
        with self.bus.lock:
            item = next((i for i in self.store.items(self.cid) if i["id"] == n and i["kind"] == "user" and i["data"].get("state") == "waiting"), None)
            if not item:
                raise SandboxError("That message was already sent.")
            self.store.delete_item(self.cid, n)
            self.live.pop(n, None)
            self.bus.send({"type": "removed", "chat": self.cid, "id": n})
            if item["data"].get("held"):
                self._let_go()
            return item["data"]

    def rewind(self, n):
        """Go back to just before one of the user's messages. Returns what was in it. Files are not part of this."""
        with self.bus.lock:
            if self.state != "idle":
                raise SandboxError("The model is still working. Stop it first.")
            if self.parent:
                raise SandboxError("The messages of a subagent can't be changed.")
            items = self.store.items(self.cid)
            item = next((i for i in items if i["id"] == n and i["kind"] == "user"), None)
            if not item or "at" not in item["data"]:
                raise SandboxError("This message can't be edited.")
            segment, row, block = item["data"]["at"]
            children = {i["data"].get("child") or i["data"]["job"] for i in items if i["id"] >= n and (i["data"].get("child") or i["data"].get("job"))}
            rows, pending = self.store.sent(self.cid, segment), self.pending()
            sent = row < len(rows)  # or it already moved back, because a later message that went along with it was taken back
            before, since = (rows[row]["content"] if sent else pending)[:block], pending if sent else pending[block:]
            old = lambda b: str(b.get("text", "")).startswith(("[Shared folders:", BACK)) or T.says(str(b.get("text", "")), *T.NOTES)  # said again below, or with the next message
            stale = [n for n, b in enumerate(before) if old(b)]
            kept = [dict(b, back=True) for n, b in enumerate(before) if n not in stale]  # part of what is kept now, so it goes when you go back further
            for i in items:  # messages that went along in the same row and stay
                at = i["data"].get("at")
                if i["id"] < n and at and at[:2] == [segment, row]:
                    at[2] -= sum(s < at[2] for s in stale)
                    self.change(i)
            kept += [b for b in since if b["type"] != "tool_result" and not b.get("back") and not old(b) and (b["agent"] not in children if b.get("agent") else not b.get("wake"))]
            # What subagents from before this point have reported since then would be lost.
            have = [t for s in range(segment + 1) for r in (rows[:row] if s == segment else self.store.sent(self.cid, s)) for b in r["content"] for t in (b.get("text"), b.get("content")) if isinstance(t, str)] + [b["text"] for b in kept if b["type"] == "text"]
            kept += [{"type": "text", "text": t, "back": True} for i in items if i["id"] < n for t in i["data"].get("said", ()) if not any(t in h for h in have)]
            if row:  # what the model was told about folders after this point is gone
                kept.append({"type": "text", "text": self._folders_now()})
            gone, note = [i for i in items if i["id"] >= n], ""
            if any(FILES_STAY in str(b.get("text", "")) for b in [before[n] for n in stale] + since) or any(i["kind"] == "tool" and i["data"].get("name") in CHANGING for i in gone) \
                    or any(FILES_STAY in b.get("text", "") for s in range(segment, self.chat()["segment"] + 1) for r in self.store.sent(self.cid, s)[row if s == segment else 0:] if r["role"] == "user" for b in r["content"]):
                note = " What you did after it is no longer in it, but " + FILES_STAY
            # The time makes it a new request, or sending the same words again would only bring the old reply back.
            kept.append({"type": "text", "text": "%s at %s.%s]" % (BACK, time.strftime("%H:%M:%S"), note)})
            self.store.rewind(self.cid, segment, row, n, pending=json.dumps(kept), tokens=0, working=0)  # after a restart, it was perhaps about to go on
            jobs = [self.team.jobs.all.pop(i["data"]["job"], None) for i in gone if i["data"].get("job")]
            members = [self.team.members.pop(i["data"]["child"], None) for i in gone if i["data"].get("child")]
            self.engine.browsers.forget(self.cid)
            self.live = {}
            self.bus.send({"type": "rewound", "chat": self.cid})
            self.engine.changed(self.cid)
        for j in filter(None, jobs + members):
            j.by = "user"
            if hasattr(j, "cancel"):
                j.cancel.set()
        for j in filter(None, jobs):
            j.over.wait(15)
        for i in gone:
            if i["data"].get("child") and self.store.chat(i["data"]["child"]):
                with contextlib.suppress(SandboxError):
                    self.engine.run(i["data"]["child"]).stop(wait=20)
                    cost = self.store.cost(i["data"]["child"])
                    self.engine.delete(i["data"]["child"], keep_archive=False)
                    self.store.spend(self.cid, 0, cost)  # that money is gone all the same
        self.team.fill()
        return {k: item["data"].get(k) for k in ("text", "images", "files")}

    def _past_errors(self):
        """The chat goes on, so these have nothing left to try again."""
        for item in self.store.items(self.cid):
            if item["kind"] == "error" and item["data"].get("retry"):
                self.change(item, retry=False)
            if item["data"].get("edit"):
                self.change(item, edit=None)

    def retry(self):
        with self.bus.lock:
            if self.state != "idle":
                raise SandboxError("The model is already working.")
            self._past_errors()
            segment = self.chat()["segment"]
            rows = self.store.sent(self.cid, segment)
            if len(rows) > 1 and rows[-1]["content"] == [{"type": "text", "text": NO_REPLY}] and not self._something() \
                    and not any((i["data"].get("at") or [0, 0])[1] >= len(rows) and i["data"]["at"][0] == segment for i in self.store.items(self.cid)):  # the message after a failed reply was taken back
                self.store.rewind(self.cid, segment, len(rows) - 1, 1 << 62)
            self._start(again=True)

    def summarize(self):
        with self.bus.lock:
            if self.state != "idle":
                raise SandboxError("Wait until the model is done, or stop it first.")
            if not self.store.sent(self.cid, self.chat()["segment"]):
                raise SandboxError("There is nothing to summarize yet.")
            self._start(only_summary=True)

    def _halt(self, on):
        """Remember that you pressed stop, also for after a restart."""
        if self.halted != on:
            self.halted = on
            self.store.update(self.cid, halted=int(on))

    def go_on(self):
        """Qubane was closed while this chat in persistent mode was at work."""
        with self.bus.lock:
            chat = self.chat()
            if not self.engine.goes_on(chat):  # you turned it off, or pressed stop, before it was its turn
                self.team.halt_all()
                if chat["working"] and self.state == "idle":
                    self.store.update(self.cid, working=0)
                    self.add("error", text=CLOSED, retry=True)
                return
            self.team.fill()
            if chat["working"] and self.state == "idle":
                self._start(again=True)
            else:
                self.team.knock()

    def stop(self, wait=0, closing=False):
        """closing: it's not you who stops it. Qubane ends."""
        with self.bus.lock:
            busy, thread = self.state != "idle", self.thread
            if closing:
                self.closing = not self.halted if busy else self.closing  # it's asked twice, and the second time it may have stopped already
            else:
                self._halt(True)
            if busy:
                self.hurry = False
                self._stop()
        if busy and wait and thread:
            thread.join(wait)
            if thread.is_alive():
                raise SandboxError("The model could not be stopped yet. Try again in a moment.")

    def _stop(self):
        """Call this with the lock held, after seeing that the chat is busy: a turn that just ended must not be stopped."""
        writing = self.state == "thinking"
        self.set_state("stopping")
        self.cancel.set()
        self.wake.set()
        if self.question:
            self.question[1].set()
        if writing:
            self.told.clear()
            threading.Thread(target=self._interrupt, args=(self.close,), daemon=True).start()

    def _interrupt(self, close):
        known = False
        try:
            known = self.links.interrupt(self.asking or self.chat()["model"], self.session())
        except Exception as e:
            log.warning("the model could not be told to stop: %s", e)
        finally:
            self.told.set()
        if known:
            time.sleep(3)  # the reply ends by itself
        if close:
            close()

    def choose(self, n, choice=None, text=""):
        """The user picked one of the choices of ask_user, or wrote an answer of their own."""
        with self.bus.lock:
            if not self.question or self.question[0]["id"] != n or self.question[0]["data"]["name"] != "ask_user":
                raise SandboxError("This question isn't open any more.")
            if text.strip():
                self.question[2].update(text=text.strip())
                return self.question[1].set()
            choices = [c["label"] for c in self.question[0]["data"]["input"]["choices"]]
            if not isinstance(choice, int) or not 0 <= choice < len(choices):
                raise SandboxError("That isn't one of the choices.")
            self.question[2].update(chosen=choice, text=choices[choice])
            self.question[1].set()

    def permit(self, n, how, message=""):
        """The user's answer to whether the model may use a tool of an MCP server: once, chat or no."""
        with self.bus.lock:
            if not self.question or self.question[0]["id"] != n or not self.question[0]["data"].get("permit"):
                raise SandboxError("This request isn't open any more.")
            if how not in ("once", "chat", "no"):
                raise SandboxError("The answer must be once, chat or no.")
            self.question[2].update(permit=how, message=str(message).strip()[:2000])
            self.question[1].set()

    def answer(self, n, approve, path=None, level="read", confirmed=False, message="", seen=None):
        """The user's decision about a folder request."""
        with self.bus.lock:
            if not self.question or self.question[0]["id"] != n:
                raise SandboxError("This request isn't open any more.")
            item, event, answer = self.question
            self.question = None if approve else self.question
        try:
            self._answer(item, answer, approve, path, level, confirmed, message, seen)
        except BaseException:
            with self.bus.lock:
                self.question = (item, event, answer)
                if self.cancel.is_set():
                    event.set()
            raise
        event.set()

    def _answer(self, item, answer, approve, path, level, confirmed, message, seen):
        if item["data"]["name"] == "ask_user":
            raise SandboxError("This is a question. Choose an answer, or write one.")
        if item["data"]["name"] == "mcp":
            raise SandboxError("That needs another answer.")
        if approve:
            asked = item["data"]
            path = path or asked["real"]
            same = next((f for f in self.store.folders(self.cid) if f["path"] == path or f["kind"] == "windows" and f["path"].lower() == str(path).lower()), None) if "pick" in asked else None
            order = ("read", "review", "write")
            if same and level in order and order.index(level) <= order.index(same["level"]):
                level = same["level"]  # it has that already, so nothing is taken away
            again = asked.get("raise") or same and same["name"]
            if asked.get("raise") and not any(f["name"] == again and f["path"] == asked["shared"] for f in self.store.folders(self.cid)):
                raise SandboxError("/shared/%s isn't that folder any more. Say no here, or share the folder yourself." % again)
            if not path:
                raise SandboxError("Choose a folder first.")
            if again:
                if not same or same["level"] != level:
                    self.box.set_level(self.cid, again, level, confirmed)
                answer.update(name=again, level=level, path=path)
            else:
                f = self.box.add_folder(self.cid, path, level, confirmed=confirmed, seen=asked["real"] if path == asked["real"] else seen)
                answer.update(name=f["name"], level=level, path=f["path"])
            self.engine.changed(self.cid)
        answer.update(approved=bool(approve), message=str(message).strip()[:2000])

    # ---------------------------------------------------------------- one turn

    def session(self):
        return "qubane-" + self.cid

    def _start(self, again=False, only_summary=False):
        self.cancel, self.hurry, self.push = threading.Event(), False, True  # a new turn takes along whatever is waiting
        self.closing, self.summing, self.tried = False, None, set()
        if not only_summary:  # after a stop, a summary doesn't change that you want it to wait
            self._halt(False)
            self._past_errors()
        now, model = time.time(), self.chat()["model"] or self.links.full(self.settings.model)  # it keeps the one that it begins with
        self.store.update(self.cid, model=model, working=2 if only_summary else 1, used=now, **{} if only_summary else {"talked": now})  # 2: there is nothing to go on with after a restart
        self.set_state("thinking")
        self.thread = threading.Thread(target=self._work, args=(again, only_summary), daemon=True)
        self.thread.start()

    def _work(self, again, only_summary):
        fine = stopped = False
        try:
            if only_summary:
                rows = self.store.sent(self.cid, self.chat()["segment"])
                self._summarize(resume=False, unanswered=rows[-1]["role"] == "user")
            else:
                self._turn(again)
            fine = True
        except Stopped:
            stopped = True
            if not self.closing:
                self._no_nap("Then it was stopped.")
        except Exception as e:
            if not isinstance(e, (ModelError, SandboxError)):
                log.exception("chat %s", self.cid)
            text = self.links.explain(e) if isinstance(e, ModelError) else str(e) if isinstance(e, SandboxError) else "Something went wrong inside Qubane: %s: %s" % (type(e).__name__, e)
            try:
                if chat := self.store.chat(self.cid):
                    retry, out = not only_summary and not self.parent, isinstance(e, ModelError) and e.kind in ("authentication_error", "not_connected")
                    if out and retry and chat["persistent"]:
                        text += " The model goes on by itself after that."
                    self.add("error", text=text, retry=retry, **({"signed_out": True} if out else {}))
                    task = self.task or next((i["data"]["task"]["id"] for i in self._waiting() if i["data"].get("task")), None)
                    if task:
                        self.engine.schedule.failed(task, text)
            except Exception:  # such as a full disk
                log.exception("chat %s: the error could not be saved", self.cid)
        finally:
            with self.bus.lock:
                self.live, self.saved_at, self.close, self.question, self.state, self.task = {}, {}, None, None, "idle", None  # whatever happens below, the chat can go on
                try:
                    if self.store.chat(self.cid):
                        left = self._waiting() or not only_summary  # else there is nothing to go on with
                        now = time.time()
                        self.store.update(self.cid, working=int(stopped and self.closing and bool(left)), used=now, **{} if only_summary or self.closing else {"talked": now})
                except Exception:
                    log.exception("chat %s", self.cid)
                    fine = False
                if (fine or self.hurry) and self.store.chat(self.cid) and self._waiting():  # a message that came at the very end, or after a stop
                    self._start()
                elif fine:  # after an error, they wait for "Try again" or your next message
                    self.team.knock()
                self.engine.changed(self.cid)
                if self.state == "idle" and not self.cancel.is_set() and not (fine and self.team.active()):  # not when you stopped it, or while subagents still work
                    self._tell("done" if fine else "error")

    def _tell(self, what):
        """Outside the page, for when you aren't looking."""
        if self.engine.desktop and not self.parent:
            self.engine.desktop.tell(self.cid, what)

    def _turn(self, again):
        """Until the model is done. In persistent mode, an error that can go away by itself doesn't end it."""
        rested = self.reminders = self.cuts = 0
        self.nap = None
        while True:
            before = self.replies
            try:
                return self._steps(again)
            except (ModelError, SandboxError) as e:  # the second when Docker isn't there, such as while the PC starts
                if self.replies != before:
                    rested, self.nap = 0, None
                if not self._patient() or isinstance(e, ModelError) and e.kind not in PASSING:
                    raise
                self._rest(e, NAPS[min(rested, len(NAPS) - 1)])
                if self.cancel.is_set():
                    self._after_stop([])
                elif not self._patient():  # turned off meanwhile
                    self._no_nap("Persistent mode was turned off, so it wasn't tried again.")
                    raise
                rested, again = rested + 1, True

    def _patient(self):
        """In persistent mode, errors that go away by themselves are waited out. That goes for its subagents too."""
        return any(chat["persistent"] for chat in (self.store.chat(self.cid), self.store.chat(self.parent)) if chat)

    def _rest(self, e, seconds):
        """Until the next try, or until something happens that makes one worthwhile."""
        text = (self.links.explain(e) if isinstance(e, ModelError) else str(e)).replace("Try again in a moment.", "").rstrip()
        text, model, this = text + "." * (text[-1:] not in ".!?"), self.asking or self.chat()["model"], object()
        limited = isinstance(e, ModelError) and e.kind == "spending_limit"
        next_try = e.until if limited else time.time() + seconds

        def tell(until=None):
            said = "%s The model goes on by itself when it starts again, or when you change it." % text if limited else "%s%s Trying again %s." % (text, " The plan starts again %s." % when(until) if until else "", when(next_try + 30))
            self.why = text
            if self.nap and any(i["id"] > self.nap["id"] and i["data"].get("state") != "waiting" for i in self.store.items(self.cid)):  # it stands below what came since
                self.store.delete_item(self.cid, self.nap["id"])
                self.live.pop(self.nap["id"], None)
                self.bus.send({"type": "removed", "chat": self.cid, "id": self.nap["id"]})
                self.nap = None
            if self.nap:
                self.change(self.nap, text=said)
            else:
                self.nap = self.add("notice", text=said)

        def known():  # it became known when the plan starts again
            until = self.links.again(e, model, lambda: None)
            with self.bus.lock:
                if until and self.resting is this:
                    tell(until)
        with self.bus.lock:
            self.wake.clear()
            before, self.tried = self.tried, {i["id"] for i in self._waiting()}
            limit = self.links.limit(self.links.link(model)) if limited else None
            if self.cancel.is_set() or self.tried - before or not self._patient() or limited and (not limit or limit["spent"] < limit["dollars"]):  # a message that came meanwhile, or you changed something
                return
            self.resting, self.limited = this, limited
            until = None if limited else self.links.again(e, model, known)
            next_try = min(next_try, until + 1) if until else next_try
            tell(until)
            self.set_state("resting")
        end = time.monotonic() + next_try - time.time()  # whichever comes first: the PC may sleep, and its clock can be set back
        while (left := min(next_try - time.time(), end - time.monotonic())) > 0 and not self.wake.wait(min(left, 60)):
            pass
        with self.bus.lock:
            self.resting, self.limited = None, False

    def _no_nap(self, how):
        """The notice about the next try says how it ended instead."""
        if self.nap:
            self.change(self.nap, text="%s %s" % (self.why, how))
            self.nap = None

    def _go_on(self):
        """The model ended its turn. Returns True when it should go on by itself anyway."""
        if self._something() or not self.chat()["persistent"]:
            return False
        if self.reminders >= REMINDERS:
            self.add("notice", text="The model answered %d reminders in a row without doing anything, so Qubane stopped sending them. Persistent mode is still on." % REMINDERS)
            return False
        self.reminders += 1
        self.add("notice", text="Persistent mode: the model stopped without finishing, so it was told to go on.")
        self.add_pending([{"type": "text", "text": T.GO_ON, "wake": True}])
        return True

    def _steps(self, again):
        summarized = False
        while True:
            chat = self.chat()
            if (again or self._something()) and (self._waiting() or [b.get("content") for b in self.pending()] not in ([T.SURE], [T.LAST])) and chat["tokens"] >= self.links.room(chat["model"]) * self.settings.summarize_at_percent / 100:
                self._summarize(unanswered=again)
            if not self._deliver():
                rows = self.store.sent(self.cid, self.chat()["segment"])
                if not again or not rows or rows[-1]["role"] != "user":
                    return
            again = False
            try:
                calls = self._ask()
            except ModelError as e:
                if "prompt is too long" in str(e).lower() and not summarized:
                    summarized = self.too_long = True
                    try:
                        self._summarize(unanswered=True)
                    finally:
                        self.too_long = False
                    continue
                raise
            except CutOff:
                self.add_pending([{"type": "text", "text": T.CUT_OFF, "wake": "middle"}])
                self.cuts += 1
                if self.cuts > CUTS:
                    raise ModelError("output_limit", "The model reached the output limit many times in a row. What it wrote is kept. \"Try again\" lets it go on.")
                self.add("notice", text="The reply reached the output limit, so the model is going on where it stopped.")
                continue
            summarized = False
            if self.cancel.is_set():
                self._after_stop(calls)
                continue
            if not calls:
                if self._answers(T.LAST) or self.refused or not self._go_on():  # a reminder would only be refused as well
                    if not self._something():
                        return
                continue
            if any(call["name"] != "finish" for call in calls):
                self.reminders = self.cuts = 0
            for call in calls:
                self._tool(call)
                if self.cancel.is_set():
                    break
            if self.cancel.is_set():
                self._after_stop(self.calls_without_results())

    def _after_stop(self, calls):
        """Close every open call. Then end the turn, or go on when the user wanted to send a message at once."""
        self.told.wait(20)  # or the stop could hit the next request
        self.add_pending([{"type": "tool_result", "tool_use_id": c["id"], "is_error": True, "content": "Not run: %s." % ("Qubane was closed" if self.closing else "the user pressed stop")} for c in calls
                          if c["id"] not in {b.get("tool_use_id") for b in self.pending()}])
        for item in list(self.live.values()):
            if item["data"].get("state") in ("running", "writing", "waiting") and item["kind"] != "user":
                self.change(item, state="stopped")
        with self.bus.lock:
            if self.hurry and not self._waiting():  # you took the message back, or are changing it
                self.hurry = False
                self._halt(True)
            if not self.hurry:
                raise Stopped
            self.cancel, self.hurry, self.push = threading.Event(), False, True
            self.set_state("thinking")

    def _something(self):
        """Is there anything to send: a message, a tool's result, or a reason to go on?"""
        return bool(self._waiting()) or any(b["type"] == "tool_result" or b.get("wake") for b in self.pending())

    def _answers(self, text):
        """Was this answer of finish all that the model had before what it just said?"""
        row = next((r for r in reversed(self.store.sent(self.cid, self.chat()["segment"])) if r["role"] == "user"), {"content": []})
        return [b.get("content") for b in row["content"]] == [text]

    def _deliver(self):
        """Put everything that is waiting into one message. Returns False when there is nothing to say."""
        with self.bus.lock:
            chat = self.chat()
            rows = without_blocked(self.store.sent(self.cid, chat["segment"]))
            waiting = self._waiting()
            pending = json.loads(chat["pending"])
            busy = any(b["type"] == "tool_result" or b.get("wake") == "middle" for b in pending) and not self.push
            if busy and self.settings.messages == "turn" and not self.parent:
                waiting = []
            self.push = False
            if not self._something():
                return False
            pending = [{k: v for k, v in b.items() if k not in ("wake", "back", "edited", "was", "agent", "end_turn")} for b in pending]  # Qubane's own marks. 1.0.0 had the last one
            blocks = [b for b in pending if b["type"] == "tool_result"] + [b for b in pending if b["type"] != "tool_result"]
            if not rows:
                blocks.append({"type": "text", "text": self._folders_now()})
            blocks += self._modes(chat, rows)
            new = []
            if rows and rows[-1]["role"] == "user":  # what was sent last never got a reply. Its pictures go along again
                new = [("assistant", [{"type": "text", "text": NO_REPLY}])]
                unseen = [b for b in rows[-1]["content"] if b["type"] == "image"]
                if unseen:
                    first = sum(b["type"] == "tool_result" for b in blocks)
                    blocks[first:first] = [{"type": "text", "text": "[From the message before:]"}] + unseen
            for item in waiting:
                d = item["data"]
                d["state"], d["at"] = "sent", [chat["segment"], len(rows) + len(new), len(blocks)]  # to find it again when you edit it
                if d.get("task"):
                    self.task = d["task"]["id"]
                    blocks.append({"type": "text", "text": task_note(d["task"], self.store.chat(d["task"]["source"]) if d["task"].get("source") else None)})
                elif busy:
                    blocks.append({"type": "text", "text": MORE if self.parent else NOW})
                blocks += [{"type": "image", "source": {"type": "base64", "media_type": m["type"], "data": m["data"]}} for m in d.get("images", [])]
                if d.get("files"):
                    blocks.append({"type": "text", "text": "[The user attached: %s]" % ", ".join(d["files"])})
                started = not d.get("task") and not self.parent and self._started(d, chat)
                if started:
                    blocks.append({"type": "text", "text": started})
                if d["text"]:
                    blocks.append({"type": "text", "text": d["text"]})
            old = [i["id"] for i in waiting]
            self.store.add_sent(self.cid, chat["segment"], new + [("user", blocks)], waiting, pending="[]")
            for n, item in zip(old, waiting):
                if item["id"] != n:  # it now stands where it was really said, after what came while it waited
                    self.live.pop(n, None)
                    self.live[item["id"]] = item
                    self.bus.send({"type": "removed", "chat": self.cid, "id": n})
                self.bus.send({"type": "item", "chat": self.cid, "item": json.loads(json.dumps(item))})
        if waiting and not chat["titled"]:
            threading.Thread(target=self._title, args=(waiting[0]["data"]["text"],), daemon=True).start()
        return True

    def _started(self, d, chat):
        """You began the message with /name of a skill: its instructions go along."""
        m = re.match(r"/([a-z0-9][a-z0-9-]*)(?:\s+(.*))?$", d["text"], re.S)
        skill = self.engine.skills.get(m.group(1)) if m else None
        if not skill or skill["auto"] == "off" or "skill" in self._off(self.engine.chat_info(chat)):
            return None
        d["skill"] = skill["name"]
        self.engine.skills.started(self.cid, skill["name"])
        with contextlib.suppress(OSError):
            self.engine.skills.lend(self.cid)
        return '[The user started the skill %s with this message. Its instructions:]\n\n%s' % (skill["name"], self.engine.skills.instructions(skill, m.group(2) or ""))

    def _folders_now(self):
        have = self.store.folders(self.where) if self.mode != "none" else []
        return "[Shared folders: %s]" % ("; ".join("/shared/%s is %s, %s" % (f["name"], self.box.real_path(f), ACCESS[f["level"]]) for f in have) or "none yet")

    def _title(self, text):
        title = " ".join(text.split())[:48]
        with self.bus.lock:
            chat = self.store.chat(self.cid)
            if not chat or chat["titled"]:  # deleted, or named by the user in the meantime
                return
            self.store.update(self.cid, titled=1, title=title or chat["title"])
            self.engine.changed(self.cid)
        if self.settings.title_model == "none":
            return
        with contextlib.suppress(ModelError, SandboxError):
            model = self.links.full(self.settings.title_model or self.chat()["model"])
            said, used = self.links.ask(model, TITLE, text[:4000])
            self._spent(model, used)
            better = " ".join(said.split()).strip("\"'.")
            with self.bus.lock:
                chat = self.store.chat(self.cid)
                if 0 < len(better) <= 80 and chat and chat["title"] == (title or "New chat"):  # not renamed meanwhile
                    self.store.update(self.cid, title=better)
                    self.engine.changed(self.cid)

    def _request(self, messages):
        chat, s = self.engine.chat_info(self.chat()), self.settings
        summed = T.is_summed(chat["model"])
        system = (T.AGENT % T.PLACES[self.mode] if self.parent else T.PROMPT + (T.SUMMED if summed else "")) + ("\n\nThe user's own instructions:\n" + s.instructions.strip() if s.instructions.strip() and self.mode != "picked" else "")
        return {"model": chat["model"], "max_tokens": 64000, "system": system, "messages": messages, "tools": T.definitions(self._off(chat), not self.parent),
                "thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": chat["effort"]}}

    def _off(self, chat):
        return chat["tools_off"] + (["background"] if {"spawn_agent", "shell"} <= set(chat["tools_off"]) else []) + (T.for_agent(self.mode) if self.parent else [])

    def _ask(self):
        """Get one reply. Returns the calls to run. Raises ModelError, and then nothing of the reply counts."""
        self.set_state("thinking")
        segment = self.chat()["segment"]
        body = self._request(without_blocked(self.store.sent(self.cid, segment)))
        blocks, items, stop, reason, tokens, cut, direct = {}, {}, None, "", 0, False, self.links.direct(body["model"])
        mark = self.links.mark(body["model"]) if direct else ""
        self.asking = body["model"]
        try:
            for ev in self.links.stream(body, self.session(), opened=self._opened, steady=bool(self.parent)):
                kind, n = ev["type"], ev.get("index")
                if kind == "note":
                    self.add("notice", text=ev["text"])
                elif kind == "content_block_start":
                    block = dict(ev["content_block"], json="", done=False)
                    blocks[n] = block
                    if block["type"] == "tool_use":
                        items[n] = self.add("tool", name=block["name"], label=T.LABELS.get(block["name"], block["name"]), state="writing")
                elif kind == "content_block_delta" and n in blocks:
                    self._delta(blocks[n], items, n, ev["delta"], body)
                elif kind == "content_block_stop" and n in blocks:
                    blocks[n].update(done=True, kept=ev.get("kept"), phase=ev.get("phase"))
                    if n in items:
                        if is_message(blocks[n].get("signature")):
                            items[n]["kind"], blocks[n]["update"] = "text", True
                        self._block_done(blocks[n], items[n])
                elif kind == "spent":  # by a try that broke off before it said anything
                    self._spent(body["model"], ev["usage"])
                elif kind == "message_delta":
                    stop, reason = ev["delta"].get("stop_reason"), ev["delta"].get("stop_details")
                    u = ev.get("usage") or {}
                    self._spent(body["model"], u)
                    tokens = sum(v for k, v in u.items() if k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens") and isinstance(v, int))
        except ModelError as e:
            if getattr(e, "used", None):
                self._spent(body["model"], e.used)
            cut = "output token maximum" in str(e)  # Claude Code went on by itself a few times, and gave up. It remembers it all
            if e.kind == "refusal":
                stop, reason = "refusal", str(e)
            elif not self.cancel.is_set() and not cut:
                for item in items.values():
                    self.change(item, state="failed" if item["kind"] == "tool" else "cut")
                raise
        finally:
            self.close = None
        stopped = self.cancel.is_set()
        if stop in ("max_tokens", "model_context_window_exceeded") and not any(b["type"] == "tool_use" and b["done"] and isinstance(b.get("input"), dict) for b in blocks.values()):
            cut = True
        elif stop in ("max_tokens", "model_context_window_exceeded"):  # what is complete can run
            stop = "tool_use"
        content, calls = [], []
        for n in sorted(blocks):
            b = blocks[n]
            if b.get("kept") and b["done"]:
                content.append({"type": "kept", "by": mark, "block": b["kept"]})
            if b.get("update"):
                content.append({"type": "text", "text": b["thinking"], "update": True})
            if b["type"] == "text" and b.get("text", "").strip():
                content.append(dict({"type": "text", "text": b["text"]}, **({"phase": b["phase"]} if b.get("phase") else {})))
            elif b["type"] == "tool_use" and b["done"] and (isinstance(b.get("input"), dict) or stop == "tool_use"):
                b["input"] = b["input"] if isinstance(b["input"], dict) else {}  # cut off or unreadable: the model gets told what is missing
                call = {"type": "tool_use", "id": b["id"], "name": b["name"], "input": b["input"]}
                if stop != "tool_use" and not stopped:  # its input was wrong, the model was told, and has already gone on
                    self.change(items[n], state="failed", text=T.check(b["name"], b["input"]) or "The input was wrong.")
                else:
                    calls.append((call, items[n]))
                content.append(call)
        ready = {id(item) for _, item in calls}
        for item in items.values():
            if item["data"].get("state") == "writing" and (stopped or id(item) not in ready):
                self.change(item, state="stopped" if stopped else "failed" if item["kind"] == "tool" else "done")
        if stopped and items:
            self.change(items[max(items)], state="stopped")
        extra = {"tokens": tokens} if tokens else {}
        self.store.update(self.cid, wrote=body["model"])
        self.refused = stop == "refusal" and not stopped
        if self.refused:
            content = self._block(segment, body["model"], reason)
        self.store.add_sent(self.cid, segment, [("assistant", content or [{"type": "text", "text": NO_REPLY}])], **extra)
        if tokens:
            self.store.spend(self.cid, tokens, 0)
            self.engine.changed(self.cid)
            if self.parent:
                self.engine.changed(self.parent)  # its cost counts there as well
        self.replies += 1
        if not stopped:
            self.nap = None  # it worked
        if cut and not stopped:
            raise CutOff
        if not self.refused and not cut and not any(b["type"] != "kept" for b in content) and not stopped and not self._answers(T.LAST):
            self.add("notice", text="The model ended its turn without writing anything. Send a message to go on.")
        self.calls, self.alone = {call["id"]: item for call, item in calls}, len(calls) == 1
        return [call for call, _ in calls]

    def _block(self, segment, model, reason):
        """A service blocked what was sent last. Says so on the page, and returns the row that keeps it out of the next requests."""
        rows = self.store.sent(self.cid, segment)
        last, results = rows[-1]["content"], {n for n, b in enumerate(rows[-1]["content"]) if b["type"] == "tool_result"}
        yours = [i for i in self.store.items(self.cid) if i["kind"] == "user" and (i["data"].get("at") or ())[:2] == [segment, len(rows) - 1]]
        if yours:
            out = {n for n, b in enumerate(last) if n >= yours[0]["data"]["at"][2] or b["type"] == "image"}
        else:
            texts = [b.get("text", "") for b in last]
            came = next((n for n, t in enumerate(texts) if t.startswith(CAME_LAST)), len(last))
            until = next((n for n, t in enumerate(texts) if n > came and t.startswith("[Shared folders:")), len(last))
            out = {n for n, t in enumerate(texts) if came < n < until or t.startswith(REPORTS)}
        text = "%s blocked %s%s The model won't see %s again." % (self.links.link(model).name, "this message" if yours else "what the model had just read" if results or out else "The model's reply", why_blocked(reason), "it" if yours or results or out else "that reply")
        self.add("notice", text=text, **({"edit": yours[-1]["id"]} if yours and not self.parent else {}))
        return [{"type": "blocked", "out": sorted(out | results)}, {"type": "text", "text": NO_REPLY}]

    def _no_summary(self, model, reason):
        return "%s blocked the summary%s The chat is unchanged." % (self.links.link(model).name, why_blocked(reason))

    def _spent(self, model, usage):
        self.store.spend(self.cid, 0, self.links.cost(model, usage))

    def _opened(self, close):
        self.close = close
        if self.cancel.is_set():
            close()

    def _delta(self, block, items, n, delta, body):
        kind = delta["type"]
        if kind == "input_json_delta":
            block["json"] += delta.get("partial_json", "")
            return
        field = {"text_delta": "text", "thinking_delta": "thinking", "signature_delta": "signature"}.get(kind)
        text = delta.get(field, "") if field else ""
        if not text:
            return
        block[field] = block.get(field, "") + text
        if field == "signature":
            return
        if n not in items:  # only now, so an empty block doesn't show
            if not text.strip() and field == "text":
                return
            # Newer models give their thoughts all at once, after thinking: the time counts from the last sign of life.
            items[n] = self.add("text" if field == "text" else "reasoning", text=block[field], state="writing", started=time.time() if field == "text" else self.since,
                                effort=body["output_config"]["effort"])
        else:
            self.append(items[n], text)

    def _block_done(self, block, item):
        if block["type"] == "tool_use":
            try:
                block["input"] = json.loads(block["json"] or "{}")
            except ValueError:
                block["input"] = None
            self.change(item, input=block["input"] if isinstance(block["input"], dict) else {})
        else:
            self.change(item, state="done", seconds=round(time.time() - item["data"]["started"], 1))
        self.since = time.time()

    # ---------------------------------------------------------------- tools

    def _tool(self, call):
        name, given, item = call["name"], call["input"], self.calls[call["id"]]
        started, shown = time.time(), [0]
        self.set_state("tool")
        self.change(item, state="running", started=started)

        def on_output(text):
            room = SHOWN - shown[0]
            if room > 0:
                shown[0] += len(text)
                self.append(item, text[:room], "output")
        extra, failed = {}, False
        try:
            wrong = T.check(name, given)
            if name in self._off(self.engine.chat_info(self.chat())):
                wrong = "The user turned this tool off."
            if wrong:
                raise T.Failed(wrong)
            if name == "finish":
                if not self.alone:
                    raise T.Failed("Not finished: you called other tools in the same reply. Look at their results first, then call finish alone.")
                if not self.chat()["persistent"]:
                    raise T.Failed(T.NOT_ON)
                if given.get("reason") == "waiting" and not (self.store.has_tasks(self.cid) or self.team.jobs.active() or self.team.active()):
                    raise T.Failed(T.NO_WAIT)
                sure = bool(given.get("reason")) and self._answers(T.SURE)  # not when it did something in between
                content, extra = (T.LAST, {"reason": given["reason"]}) if sure else (T.SURE, {})
            elif name == "request_folder":
                content, extra = self._request_folder(item, given)
            elif name == "show":
                content, extra = self._show(given)
            elif name == "spawn_agent":
                content, extra = self.team.spawn(item, given)
            elif name == "ask_user":
                content, extra = self._ask_user(item, given)
            elif name == "background":
                content = self.team.handle(given, self.cancel)
            elif name == "schedule":
                content, extra = self.engine.schedule.for_claude(self.cid, given)
            elif name == "memory":
                content, extra = self._memory(given)
            elif name == "skill":
                content, extra = self._skill(given)
            elif name == "mcp":
                content, extra = self._mcp(item, given)
            elif name == "websearch":
                content, extra = self.engine.tools.run(self.cid, name, given, on_output, self.cancel)
            else:
                self._get_ready("browser" if name == "browser" else "base")
                with self.box.ready(self.where) as began:
                    before = self._news(began)
                    if self.cancel.is_set():
                        raise T.Failed("Not run: the user pressed stop.")
                    try:
                        if name == "shell" and given.get("background") and not self.parent:
                            content, extra = self.team.jobs.start(item, given, self.where)
                            content += T.live_note(self.store.folders(self.where), given["command"] + " " + given.get("folder", ""))
                        elif name == "browser":
                            content, extra = self.engine.browsers.act(self.cid, self.where, given, self.cancel)
                        else:
                            content, extra = self.engine.tools.run(self.where, name, given, on_output, self.cancel)
                    except (T.Failed, SandboxError) as e:
                        raise T.Failed(before + str(e))
                    finally:
                        self.engine.count(self.where)
                if before:
                    content = before + content if isinstance(content, str) else [{"type": "text", "text": before}] + content
        except (T.Failed, SandboxError) as e:
            content, failed = str(e), True
        except Exception as e:  # The model and the user both get to know, and the chat can go on
            log.exception("tool %s in chat %s", name, self.cid)
            content, failed = "Something went wrong inside Qubane: %s: %s" % (type(e).__name__, e), True
        if extra.get("spent"):  # on reading a web page
            self._spent(*extra["spent"])
        extra = {k: v for k, v in extra.items() if k != "spent"}
        stopped = self.cancel.is_set()
        if stopped:
            note = "[Stopped by the user.]"
            if self.closing:
                note, content = "[Stopped, because Qubane was closed. It runs again now.]", content.replace("the user pressed stop", "Qubane was closed") if isinstance(content, str) else content
            content = content + "\n" + note if isinstance(content, str) else content + [{"type": "text", "text": note}]
        self.add_pending([dict({"type": "tool_result", "tool_use_id": call["id"], "content": content}, **({"is_error": True} if failed or stopped else {}))])
        if failed:
            extra = dict(extra, text=content)
        self.change(item, state="stopped" if stopped else "failed" if failed else "done", seconds=round(time.time() - started, 1), **extra)

    def _get_ready(self, which):
        """The first use can have to wait for a download."""
        images = self.box.images
        if images:
            told = lambda text: self.add("notice", text=text)
            if which == "browser":
                images.need("base", self.cancel, told)
            images.need(which, self.cancel, told)

    def _news(self, r):
        """What the model and the user should know about the start of the container."""
        now, before = r.get("not_shared", {}), self.not_shared
        if now != before or self.shown_gone:
            with self.bus.lock:
                self.not_shared, self.shown_gone = now, {}
                self.engine.changed(self.cid)
        have = [f["name"] for f in self.store.folders(self.where)]
        news = [text for name, text in now.items() if before.get(name) != text]  # once, not at every call
        news += ["/shared/%s is there again." % name for name in before if name not in now and name in have]
        said = ["[%s]" % text for text in news]
        for text in news:
            self.add("notice", text=text)
        if r["files_lost"]:
            self.box.told_files_lost(self.where)
        if r["files_lost"] and not (self.parent and self.where == self.cid):  # else its container goes whenever it's done, and it was told
            self.add("notice", text="The files in this chat's workspace were deleted, because it wasn't used for %g days. The archive is still there." % self.settings.expire_days)
            said.append("[The workspace was deleted because this chat wasn't used for a long time. /workspace is empty now. /archive is still there.]")
        if r.get("packages_lost"):
            self.box.told_packages_lost(self.where)
            names = ", ".join(r["packages_lost"])
            self.add("notice", text="This chat's container was deleted, and the system packages in it are gone: %s. The model was told, and can install them again." % names)
            said.append("[Your container was deleted and made again. The system packages you installed are gone: %s. Install them again when you need them.]" % names)
        return "\n".join(said) + "\n" if said else ""

    def _wait_for_user(self, item, **data):
        """Show this as a question, and wait. Returns the answer, which is empty when there was none."""
        event, answer = threading.Event(), {}
        with self.bus.lock:
            if self.cancel.is_set():
                return {}
            self.question = (item, event, answer)
            self.change(item, state="waiting", **data)
            self.set_state("waiting")
            self._tell("asks")
        event.wait(11 * 3600)  # Claude Code gives up after 12 hours
        with self.bus.lock:
            self.question = None
            if self.state == "waiting":
                self.set_state("tool")
        return answer

    def _ask_user(self, item, given):
        choices = [" ".join(c["label"].split()) for c in given["choices"]]
        if not given["question"].strip() or not all(choices) or len(set(choices)) < len(choices):
            raise T.Failed("It needs a question, and choices with labels that aren't empty and differ from each other.")
        answer = self._wait_for_user(item)
        if answer.get("ignored"):
            return "The user didn't choose, and wrote a message instead.", {"answer": "none"}
        if not answer:
            return "The user didn't answer%s" % ("." if self.cancel.is_set() else " for hours. Go on without it, or say what you need."), {"answer": "none"}
        if "chosen" in answer:
            return "The user chose: " + answer["text"], {"answer": answer["text"], "chosen": answer["chosen"]}
        return "The user answered in their own words: " + answer["text"], {"answer": answer["text"]}

    def _request_folder(self, item, given):
        level, path = given.get("access", "read"), (given.get("path") or "").strip()
        have = {f["name"]: f for f in self.store.folders(self.cid)}
        known = re.fullmatch(r"/shared/([^/]+)/?", path)
        if not path:  # you know where it is, and the model doesn't
            asked = {"pick": " ".join((given.get("question") or "").split())[:200], "real": "", "warnings": []}
        elif known:
            f = have.get(known.group(1))
            if not f:
                raise T.Failed("There is no %s. Give the path of the folder on the user's PC." % path)
            if f["level"] in ("write", "review") or level == "read":
                return "You already have %s, %s." % (path, ACCESS[f["level"]]), {}
            asked = {"raise": f["name"], "shared": f["path"], "real": f["path"], "warnings": self.box.look_at_folder(f["path"], level)["warnings"]}
        else:
            look = self.box.look_at_folder(path, level)
            if look["risk"]:
                raise T.Failed("Only the user can share this folder, by adding it on the page. %s" % look["reason"])
            same = next((f for f in have.values() if f["path"] == look["path"] or f["kind"] == look["kind"] == "windows" and f["path"].lower() == look["path"].lower()), None)
            if same and (same["level"] in ("write", "review") or level == "read"):
                return "This is already shared as /shared/%s, %s." % (same["name"], ACCESS[same["level"]]), {}
            asked = {"raise": same["name"], "shared": same["path"]} if same else {}
            asked.update(real=look["path"], warnings=look["warnings"])
        answer = self._wait_for_user(item, access=level, reason=given["reason"], **asked)
        said = " The user says: " + answer["message"] if answer.get("message") else ""
        if answer.get("approved"):
            return "Shared: %s is now /shared/%s, %s.%s" % (answer["path"], answer["name"], ACCESS[answer["level"]], said), {
                "answer": "approved", "level": answer["level"], "folder": answer["name"], "real": answer["path"], "said": answer.get("message", "")}
        if self.cancel.is_set():
            return "The user didn't answer.", {}
        if answer.get("ignored"):
            return "The user didn't share it, and wrote a message instead.", {"answer": "declined"}
        if not answer:
            return "The user didn't answer for hours. Go on without it, or say what you need.", {"answer": "none"}
        return "The user said no. Don't ask for this folder again unless they bring it up.%s" % said, {"answer": "declined", "said": answer.get("message", "")}

    def _memory(self, given):
        with self.bus.lock:
            known = self.engine.buckets.told(self._known(without_blocked(self.store.sent(self.cid, self.chat()["segment"])) + [{"role": "user", "content": self.pending()}]))
        name = next((n for n in known if n.casefold() == " ".join(given["bucket"].split()).casefold()), "")
        content, extra = self.engine.buckets.change(self.cid, given["bucket"], given["new"], given.get("old", ""), known.get(name))
        self.engine.memory_changed()
        return content, extra

    def _mcp(self, item, given):
        servers, root, tool = self.engine.servers, self.parent or self.cid, given.get("tool", "")
        shown = {"tool": tool}

        def now():
            """The server and what it's allowed, as you have it at this moment."""
            chat = self.store.chat(root)
            if "mcp" in self._off(self.engine.chat_info(self.chat())):
                raise T.Failed("The user turned this tool off.")
            s, allowed = servers.find(chat, given["server"])
            if s["kind"] == "local" and self.mode == "none":
                raise T.Failed("%s is a program that runs in a container, and you have none." % s["name"])
            if s["kind"] == "online" and self.box.offline(self.cid):
                raise T.Failed(T.OFF + " %s is online, so it can't be used." % s["name"])
            shown["server"] = s["name"]
            return chat, s, allowed

        def rule(s, allowed, tools):
            found = next((t for t in tools if t["name"] == tool), None)
            r = servers.rule(s, found) if found else "off"
            if r == "off":
                raise T.Failed("%s has no tool %s that you may use. Use look to see which ones there are." % (s["name"], tool or "(no name given)"))
            return found, "allow" if tool in allowed else r

        def at_it(s):
            """Its container, when it needs one."""
            return self.box.ready(self.where) if s["kind"] == "local" else contextlib.nullcontext()
        chat, s, allowed = now()
        before, most = "", self.settings.max_output_chars
        cut = lambda text: text if len(text) <= most else text[:most] + "\n[Cut off here. It was %d characters in all. Ask for less at a time.]" % len(text)
        if given["action"] == "look" or not servers.tools_of(s, root):
            with at_it(s) as began:
                before = self._news(began) if began else ""
                text = T.unless_stopped(self.cancel, lambda: servers.looked(chat, s["name"], tool if given["action"] == "look" else "", self.where))
            if given["action"] == "look":
                return before + cut(text), shown
            chat, s, allowed = now()
        found, how = rule(s, allowed, servers.tools_of(s, root))
        if how == "ask":
            if self.parent:
                raise T.Failed("The user has to agree to this each time, and a subagent can't ask. Leave it to the agent that gave you the task, and say what is to be done.")
            answer = self._wait_for_user(item, **shown, permit=True)
            if answer.get("ignored"):
                return "The user didn't allow this, and wrote a message instead.", dict(shown, answer="declined")
            if answer.get("permit") not in ("once", "chat"):
                if answer.get("permit"):
                    return "The user didn't allow this. Don't try to do the same in another way.%s" % (" They say: " + answer["message"] if answer.get("message") else ""), dict(shown, answer="declined")
                return "The user didn't answer%s" % ("." if self.cancel.is_set() else " for hours. Go on without it, or say what you need."), dict(shown, answer="none")
            if self.cancel.is_set():
                raise T.Failed("Not run: the user pressed stop.")
            was, (chat, s, allowed) = s, now()  # you may have changed something while the question was open
            if s["id"] != was["id"] or s["address"] != was["address"]:
                raise T.Failed("The user changed %s meanwhile, so nothing was done." % s["name"])
            found, how = rule(s, allowed, servers.tools_of(s, root))
            if answer["permit"] == "chat":
                servers.allow(self.cid, s["id"], tool)
            if answer.get("message"):
                before = "[The user allowed this, and says: %s]\n" % answer["message"]
                shown["said"] = answer["message"]
            self.change(item, state="running", started=time.time())
        with at_it(s) as began:
            before += self._news(began) if began else ""
            try:
                text, pictures, failed = T.unless_stopped(self.cancel, lambda: servers.call(s["id"], found, given.get("arguments", {}), self.where if s["kind"] == "local" else ""))
            finally:
                if s["kind"] == "local":
                    self.engine.count(self.where)
        text = cut(text)
        good = []
        for p in pictures:  # one that isn't what it says would make every later message fail
            with contextlib.suppress(ValueError):
                data = base64.b64decode(p["source"]["data"], validate=True)
                kind = T.image_kind(data)
                if kind:
                    good.append({"type": "image", "source": {"type": "base64", "media_type": kind, "data": base64.b64encode(data).decode()}})
        if len(good) < len(pictures):
            text += "\n[It also gave a picture that can't be read.]"
        shown["output"] = text[:SHOWN]
        if failed:
            raise T.Failed(before + (text or "It didn't work, and %s didn't say why." % s["name"]))
        if good:
            shown["image"], *shown["pictures"] = ["data:%s;base64,%s" % (p["source"]["media_type"], p["source"]["data"]) for p in good]
        return ([{"type": "text", "text": before + (text or "(a picture)")}] + good if good else before + (text or "(it gave nothing back)")), shown

    def _skill(self, given):
        skills = self.engine.skills
        if given["action"] == "use":
            skill = skills.get(given.get("name", "").strip().lstrip("/"))
            if not skill or skill["auto"] == "off":
                raise T.Failed("There is no skill %s. %s" % (given.get("name", "(no name given)"), "You can start: " + ", ".join(s["name"] for s in skills.all() if s["auto"] == "claude") if skills.listed() else "The user hasn't added any."))
            if skill["auto"] == "you" and skill["name"] not in json.loads(self.store.chat(self.parent or self.cid)["skills"]):
                raise T.Failed("Only the user can start %s, by beginning a message with /%s." % (skill["name"], skill["name"]))
            with contextlib.suppress(OSError):
                skills.lend(self.parent or self.cid)
            return skills.instructions(skill, files=self.mode != "none"), {"skill": skill["name"]}
        if self.parent:
            raise T.Failed("A subagent can't propose skills. Give your skill back as files.")
        if not given.get("folder"):
            raise T.Failed("Give the folder that has the SKILL.md.")
        files = tidy(self.box.read_folder(self.where, T.full(given["folder"])))
        names, about = skills.look(files)
        token = secrets.token_hex(8)
        os.makedirs(self.box._dir(self.cid), exist_ok=True)
        with open(self.engine._proposal(self.cid, token), "w", encoding="utf-8") as f:
            json.dump({p: [base64.b64encode(d).decode(), runs] for p, (d, runs) in files.items()}, f)
        return "The user can see your skill %s now, and add it. You'll hear about it when they do." % ", ".join(names), {
            "proposed": {"names": names, "about": about, "text": files["SKILL.md"][0].decode("utf-8", "replace")[:100000], "others": sorted(p for p in files if p != "SKILL.md")[:200], "more": max(0, len(files) - 201), "file": token, "added": False}}

    def _show(self, given):
        """Something for the user to look at. It opens by itself in the panel on the page, when there is room for one."""
        path, port = given.get("path"), given.get("port")
        if (path is None) == (port is None):
            raise T.Failed("Give either a path or a port.")
        if port is not None:
            if self.engine.apps and not self.engine.apps.listening(self.where, port):
                raise T.Failed("Nothing answers on port %d in the container. Start the app in the background first, and check its output." % port)
            if self.box.offline(self.cid):
                return "The app on port %d answers, but it isn't open: the user turned the internet off for this chat, and then web apps don't open in the panel. They can open it in the chat's browser, at http://localhost:%d." % (port, port), {"port": port}
            return "The app on port %d is open in the panel next to the chat now. In a narrow window, or while the user looks at something else there, it opens with a click on its name in the chat." % port, {"port": port}
        path = T.full(path)
        size = len(self.box.read_file(self.where, path, most_mb=100))
        return "The user can see %s now (%d bytes)." % (path, size), {"path": path, "kind": kind_of(path)}

    # ---------------------------------------------------------------- subagents

    def outcome(self, since=0, whole=False):
        """What it said at the end of each turn after this item, and the error the last one ended with, if any.
        whole: for one that was stopped, with what it said between its steps."""
        ends, text, wrong = [], [], None
        for i in self.store.items(self.cid):
            if i["id"] <= since:
                continue
            if i["kind"] in ("tool", "user"):
                if i["kind"] == "user" and not whole:  # it had ended its turn, and then a message came
                    ends += text
                text, wrong = text if whole else [], None
            elif i["kind"] == "error":
                wrong = i["data"]["text"]
            elif i["kind"] == "text" and i["data"].get("state") != "cut":
                text.append(i["data"]["text"])
        return "\n\n".join(ends + text).strip(), wrong

    # ---------------------------------------------------------------- summaries

    def _writer(self, chat):
        """Who writes the summary: the chat's model, or the one before it when the chat is too long for a newly chosen one."""
        now, before = self.engine.chat_info(chat)["model"], chat["wrote"] and self.links.full(chat["wrote"])
        if before and before != now and (self.too_long or chat["tokens"] > self.links.room(now) * 0.95 and self.links.room(before) > chat["tokens"]):
            link = self.links.link(before)
            if link and link.connected():
                return before
        return now

    def _summarize(self, resume=True, unanswered=False, alone=False):
        """Replace the conversation, as the model sees it, with a summary the model writes. The page keeps everything.
        unanswered: what was sent last got no reply, so it goes along with the summary and is answered then."""
        self.set_state("thinking")
        with self.bus.lock:
            chat = self.chat()
            rows, pending = without_blocked(self.store.sent(self.cid, chat["segment"])), json.loads(chat["pending"])
        results = [b for b in pending if b["type"] == "tool_result"]
        last = rows[-1]["content"] if unanswered and rows and rows[-1]["role"] == "user" else []
        # Results go along as text: after a stop, Claude Code no longer has the calls they belong to.
        now = self.engine.chat_info(chat)["model"]
        writer = now if alone else self._writer(chat)
        n = 1 + max((n for n, r in enumerate(rows) if r["role"] == "assistant" and r["content"] != [{"type": "text", "text": NO_REPLY}]), default=-1)
        if not n and self.links.link(writer) is not self.links.link(now):  # right after a summary, there is nothing that the one before could tell
            writer = now
        direct = self.links.direct(writer)
        said = rows
        if self.links.link(writer) is not self.links.link(now):  # what you wrote for the new one is nothing for the one before it
            last = [b for r in rows[n:] if r["role"] == "user" for b in r["content"]]
            came = [b for b in last if b["type"] == "tool_result"]
            said = rows[:n] + ([{"role": "user", "content": came}] if came else [])
        messages = said + [{"role": "user", "content": (results if direct else as_text(results)) + [{"type": "text", "text": SUMMARY}]}]
        item, self.summing = self.summing or self.add("summary", text="", state="writing"), None
        self.change(item, state="writing")
        text, stop = "", None
        try:
            body, less, more = dict(self._request(messages), model=writer), 0, {}
            self.asking = writer
            while True:
                text, stop = "", None
                self.change(item, text="")
                try:
                    for ev in self.links.stream(dict(body, **more), self.session(), compact=True, opened=self._opened, steady=bool(self.parent)):
                        if ev["type"] == "spent":
                            self._spent(writer, ev["usage"])
                        if ev["type"] == "message_delta":
                            stop, reason = ev["delta"].get("stop_reason"), ev["delta"].get("stop_details")
                            self._spent(writer, ev.get("usage") or {})
                        if ev["type"] == "content_block_delta" and ev["delta"].get("type") == "text_delta":
                            text += ev["delta"]["text"]
                            self.append(item, ev["delta"]["text"])
                except ModelError as e:
                    if self.cancel.is_set() or less > 5 or "prompt is too long" not in str(e).lower():
                        raise
                    body["messages"] = shorter(messages, less)
                    less += 1
                    continue
                if not direct or more or self.cancel.is_set() or stop != "tool_use":
                    break
                more = {"tool_choice": {"type": "none"}}  # it called a tool instead of writing
        except (ModelError, SandboxError) as e:
            if getattr(e, "used", None):
                self._spent(writer, e.used)
            self.change(item, state="stopped" if self.cancel.is_set() else "failed")
            if not self.cancel.is_set() and getattr(e, "kind", "") == "refusal":
                raise ModelError("refusal", self._no_summary(writer, str(e))) from None
            if not self.cancel.is_set():
                self.summing = item  # the next try goes there, or a chat that waits for days would fill up with them
                if writer != now:
                    return self._summarize(resume, unanswered, alone=True)
                raise
        finally:
            self.close = None
        if self.cancel.is_set():
            self.change(item, state="stopped")
            self.told.wait(20)  # or the stop could hit the next request
            raise Stopped
        if stop == "refusal":
            self.change(item, state="failed")
            raise ModelError("refusal", self._no_summary(writer, reason))
        if not text.strip():
            self.change(item, state="failed")
            raise ModelError("api_error", "The model didn't write a summary. The chat is unchanged.")
        if stop == "max_tokens" or direct and stop != "end_turn":  # a part of one would be all that is remembered
            self.change(item, state="failed")
            raise ModelError("api_error", "The model didn't finish the summary. The chat is unchanged.")
        blocks = [{"type": "text", "text": AFTER_SUMMARY % text, "back": True}]
        if last:
            blocks += [{"type": "text", "text": CAME_LAST + " It may be missing from the summary, and has no answer yet:", "wake": unanswered}] + [dict(b, back=True) for b in as_text(last)]
        elif results and resume:  # in the middle of a task
            blocks.append({"type": "text", "text": "Go on with the task from the next step.", "wake": "middle"})
        if self.team.active() or self.team.jobs.active():
            blocks.append({"type": "text", "text": "[This still runs in the background: %s.]" % "; ".join(["the command " + j.called() for j in self.team.jobs.active()] + ["the subagent " + m.called() for m in self.team.active()])})
        with self.bus.lock:
            now = [b for b in json.loads(self.chat()["pending"]) if b not in results]  # with what came or changed meanwhile
            for i in self.store.items(self.cid):  # a message that waits in pending, because a later one was taken back, moves along
                at = i["data"].get("at")
                if at and at[0] == chat["segment"] and at[1] >= len(rows):
                    i["data"]["at"] = [at[0] + 1, 0, len(blocks) + at[2] - len(results)]
                    self.change(i)
            self.store.add_sent(self.cid, chat["segment"], [], segment=chat["segment"] + 1, tokens=0, pending=json.dumps(blocks + now))
            self.engine.browsers.forget(self.cid)
        self.change(item, state="done")
        self.engine.changed(self.cid)
