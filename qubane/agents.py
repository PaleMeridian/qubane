"""Subagents: chats of their own that work on a part of the task, while the chat that started them goes on."""

import contextlib
import json
import logging
import os
import sqlite3
import threading
import time

from . import tools as T
from .jobs import TOLD, Jobs, spell, surely
from .sandbox import SandboxError, agents_at_once

KEPT = 10000        # characters of its words or output that the model gets when it asks
log = logging.getLogger("qubane")
GO_ON = "[Qubane was closed while you worked, and runs again now. Programs you left running may have stopped. Go on with your task from where you were.]"

ACTIVE = ("waiting", "starting", "working")
SILENT = 900        # seconds without anything new from a subagent, after which a chat in persistent mode is told. Each time twice as long
HOLD = 180          # seconds that a result waits for the other subagents, when the model has ended its turn
AGAIN = {"read": "[Your container was made again: what was in /tmp and your home folder is gone, and programs you left running have stopped.]\n\n",
         "picked": "[Your container was made again: what was in /tmp and your home folder is gone. /workspace has fresh copies of the files that were picked for you, and your earlier work isn't in them.]\n\n",
         "own": "[Your container was made again: what was in /tmp and your home folder is gone. /workspace is a fresh copy of the other agent's files, in which your earlier work isn't, unless it was put there from /workspace/agents.]\n\n"}

BACK = ("own", "picked")       # those with a workspace of their own, whose files come back
APART = ("read", *BACK)        # those with a container of their own


class Member:
    def __init__(self, cid, title, mode, item, state):
        self.cid, self.title, self.mode, self.item, self.state = cid, title, mode, item, state
        self.texts, self.fresh, self.by, self.ended, self.last = [], True, None, None, ""  # texts: what it hasn't been sent yet. fresh: it never got its task
        self.kept = False  # its container is still there, with files that couldn't be given back
        self.over = threading.Event()  # set when nothing is going on
        self.missed = None  # how it ended while the chat was being deleted
        self.began = self.sign = time.time()  # sign: when it last did something
        self.asked = 0  # how often the chat was told since then that it does nothing
        self.alone = False  # you stopped just this one, so in persistent mode the chat goes on without it
        self.said = None  # what was already told about its end, while the rest can't be saved

    def called(self):
        return "%s (id %s)" % (json.dumps(self.title, ensure_ascii=False), self.cid)


class Team:
    """The subagents of one chat. The bus lock guards everything in here."""

    def __init__(self, run):
        self.run, self.engine, self.store, self.lock = run, run.engine, run.store, run.bus.lock
        self.members, self.closed, self.timer = {}, False, None
        self.left = False  # was something under way when Qubane was closed, in a chat that goes on by itself?
        goes_on = self.engine.starting and self.engine.goes_on(self.store.chat(run.cid))
        children = self.store.children(run.cid)
        items = {i["data"]["child"]: i for i in self.store.items(run.cid) if i["data"].get("child")} if children else {}
        for cid in children:
            chat, item = self.store.chat(cid), items.get(cid)
            m = self.members[cid] = Member(cid, chat["title"], chat["mode"], item, (item or {"data": {}})["data"].get("agent", "done"))
            m.fresh = False
            m.over.set()
            m.kept = m.mode in BACK and m.state not in ACTIVE and os.path.exists(self.engine.box._dir(cid))  # else it would get a new copy over them
            if m.state in ACTIVE:  # Qubane was closed in the middle of it
                did, self.left, wake = self.store.items(cid), goes_on, {"wake": True} if goes_on else {}
                if not any(i["kind"] == "user" for i in did):
                    m.texts, m.fresh = [self._task(item)], True
                done = did and did[-1]["kind"] == "text" and did[-1]["data"].get("state") == "done" and not chat["working"]
                if done and m.state != "working":  # it was done and that was told. Then it got a message, and waited for its turn
                    m.state, said = "stopped", "[Qubane was closed before the subagent %s got your last message. Send it again if it still matters.]" % m.called()
                elif done:  # that wasn't told yet
                    m.state, text = "done", did[-1]["data"]["text"]
                    said = "[The subagent %s is done. Its last message:]\n\n%s\n\n[End of its message]" % (m.called(), text)
                    item["data"].update(result=text, said=item["data"].get("said", []) + [said])
                elif goes_on and not chat["halted"]:  # its container is still there, with what it had
                    m.state = item["data"]["agent"] = "waiting"
                    m.kept = m.mode in APART and not m.fresh and os.path.exists(self.engine.box._dir(cid))
                    m.texts = m.texts or [GO_ON]
                    m.over.clear()
                    self.store.save_item(item)
                    continue
                else:
                    wake, m.state, said = {}, "stopped", "[Qubane was closed while the subagent %s worked, so it stopped. With a message it goes on.]" % m.called()
                item["data"]["agent"] = m.state
                self.store.save_item(item)
                run.add_pending([dict({"type": "text", "agent": cid, "text": said}, **wake)])
                if m.mode in APART:
                    threading.Thread(target=self._leave, args=(m,), daemon=True).start()
        self.jobs = Jobs(self)

    def active(self):
        return [m for m in self.members.values() if m.state in ACTIVE]

    def at_work(self):
        """What the page lists as running."""
        with self.lock:
            return [{"id": j.id, "kind": "command", "title": " ".join((j.about or j.command).split())[:200], "state": "working", "began": j.began} for j in self.jobs.active() if not j.quick] + \
                [{"id": m.cid, "kind": "agent", "title": m.title, "state": m.state, "began": (m.item or {"data": {}})["data"].get("began") if m.state == "working" else None} for m in self.active()]

    # ---------------------------------------------------------------- what the model does

    def spawn(self, item, given):
        run, s = self.run, self.engine.settings
        if not given["task"].strip():
            raise T.Failed("The task is empty.")
        files, title = [f for f in given.get("files") or () if f.strip()], " ".join(given["title"].split())[:80] or "Subagent"
        mode = given.get("access") or ("picked" if files else "read")
        if files and mode != "picked":
            raise T.Failed("files only goes with the access picked. With %s it %s." % (mode, "would get no files at all" if mode == "none" else "would see much more than these"))
        if mode == "picked":
            if not files:
                raise T.Failed("Say in files what it gets, or use the access none.")
            files = self.engine.box.find(run.cid, files)
        with self.lock:
            info = self.engine.chat_info(run.chat())
            models, model = run.agent_models(info), given.get("model", "").strip()
            model = model and next((m for m in models if m in (model, self.engine.links.full(model))), model)
            if model and model not in models:
                raise T.Failed("%s isn't a model you can choose. %s" % (model, "You can choose: %s." % ", ".join(models) if len(models) > 1 else "Every subagent uses the same one here, so leave model out."))
            if model and len(models) == 1:
                raise T.Failed("Every subagent uses the same model here, so leave model out.")
            cid = self.store.new_chat(title, parent=run.cid, mode=mode)
            self.store.update(cid, model=model or models[0], effort=s.agent_effort or info["effort"], tools_off=json.dumps(info["tools_off"]), gpu=int(info["gpu"]))
            if mode in ("read", "own"):
                for f in self.store.folders(run.cid):  # as this chat sees them, with its changes that wait for review
                    self.store.add_folder(cid, f["name"], "chat", "%s/%s" % (run.cid, f["name"]), "read")
            m = self.members[cid] = Member(cid, title, mode, item, "waiting")
            run.change(item, child=cid, agent="waiting", **({"model": model} if model else {}), **({"files": files} if files else {}))
            m.texts.append(self._task(item))
            self.fill()
            place = "works on it now" if m.state != "waiting" else "starts when another one is done: %d work at the same time" % agents_at_once(s)
        return "The subagent %s %s. Its result comes to you by itself." % (m.called(), place), {}

    def _task(self, item):
        files = item["data"].get("files")
        return item["data"]["input"]["task"] + ("\n\n[You have copies of: %s]" % ", ".join(self.engine.box.copied_to(f) for f in files) if files else "")

    def handle(self, given, cancel):
        """The tool background: for subagents and commands."""
        action, cid = given["action"], given.get("id")
        if action == "list":
            with self.lock:
                return "\n".join(["Command %s %s." % (j.called(), j.how()) for j in self.jobs.all.values()] + ["Subagent %s: %s." % (m.called(), {"waiting": "waits for its turn", "starting": "is starting"}.get(m.state, m.state)) for m in self.members.values()]) \
                    or "You haven't started anything in the background in this chat."
        m, j = self.members.get(cid), self.jobs.all.get(cid)
        if cid and not m and not j:
            raise T.Failed("Nothing in the background has the id %s. Use list to see what there is." % cid)
        if action == "wait":
            return self._wait(m or j, cancel)
        if not m and not j:
            raise T.Failed("%s needs an id. Use list to see them." % action)
        if action == "output":
            return self._output(m) if m else "%s %s. %s" % (j.called(), j.how(), j.said(KEPT))
        if j:
            if action == "message":
                raise T.Failed("%s is a command. Only subagents get messages." % cid)
            if j.state != "running":
                raise T.Failed("%s isn't running: it %s." % (j.called(), j.how()))
            self.jobs.stop(j, "claude")
            end = time.time() + 40
            while not j.over.wait(0.1):
                if cancel.is_set() or time.time() > end:
                    return "It is being stopped."
            return "It %s. %s" % (j.how(), j.said(TOLD))
        if action == "message":
            text = (given.get("text") or "").strip()
            if not text:
                raise T.Failed("message needs a text.")
            return self._message(m, text)
        return self._stop(m, cancel)

    def _message(self, m, text):
        with self.lock:
            if m.state in ("waiting", "starting") and not m.by:
                m.texts.append(text)
                return "It gets your message together with its task."
            if m.state == "working" and not m.by:
                child = self.engine.run(m.cid)
                if child.state != "idle":
                    child.send(text)
                    return "It gets your message after its current step."
                # it has just ended, and its result is on the way
            m.texts.append(text)
            if m.state in ACTIVE:
                return "It's being stopped, and goes on with your message after that." if m.by else "It had just ended its turn, so its result comes first. Then it goes on with your message."
            m.state, m.by = "waiting", None
            m.over.clear()
            self._show(m)
            self.fill()
        return "It goes on with your message. Its result comes to you by itself."

    def _stop(self, m, cancel):
        with self.lock:
            if m.state not in ACTIVE:
                raise T.Failed("%s isn't working: it's %s." % (m.called(), m.state))
        self.halt(m, "claude")
        end = time.time() + 90
        while not m.over.wait(0.2):
            if cancel.is_set() or time.time() > end:
                return "It is being stopped."
        return "Stopped. " + m.last

    def _output(self, m):
        """What a subagent did and said so far."""
        items = self.store.items(m.cid)
        steps, text = [i["data"] for i in items if i["kind"] == "tool"], next((i["data"]["text"] for i in reversed(items) if i["kind"] == "text" and i["data"].get("text")), "")
        now = m.state if m.state not in ("working", "waiting", "starting") else {"waiting": "waits for its turn", "starting": "is starting"}.get(m.state) or "has been working for %s" % spell(time.time() - m.item["data"].get("began", time.time()))
        last = "\nIts last step: %s %s" % (steps[-1]["name"], json.dumps(steps[-1].get("input") or {}, ensure_ascii=False)[:500]) if steps else ""
        return "%s %s, with %d step%s so far.%s\n%s" % (m.called(), now, len(steps), "s"[:len(steps) != 1], last, "Its last words:\n\n%s\n\n[End of its words]" % text[-KEPT:] if text else "It hasn't said anything yet.")

    def _wait(self, m, cancel):
        """Until this one, or the next one, is done. What the user says goes first."""
        run, job = self.run, m if m and not isinstance(m, Member) else None
        one = job.id if job else m and m.cid
        while True:
            with self.lock:
                pending = run.pending()
                got = [b for b in pending if b.get("agent") and (not m or b["agent"] == one)]
                if got:
                    self.store.update(run.cid, pending=json.dumps([b for b in pending if b not in got]))
                    left = len(self.active()) + len(self.jobs.active())
                    return "\n\n".join(b["text"] for b in got) + ("\n\n[%d more running.]" % left if left else "")
                if not (job.state == "running" if job else m.state in ACTIVE if m else self.active() or self.jobs.active()):
                    raise T.Failed("%s, and you were already told how it ended." % (m.called() + " isn't running" if m else "Nothing is running"))
                if run._waiting() and run.settings.messages != "turn":
                    return "The user has said something, so this doesn't wait any longer. What runs goes on."
            if cancel.wait(0.2):
                raise T.Failed("Not waiting any longer: the user pressed stop. What runs goes on.")

    # ---------------------------------------------------------------- what the user does

    def halt(self, m, by="user", alone=True):
        with self.lock:
            if m.state not in ACTIVE:
                return
            m.by, m.texts, m.alone = m.by or by, m.texts[:1] if m.fresh else [], alone
            if m.state == "waiting":
                self._ended(m, "", None, "", sent=False)
                self.fill()
                return self.knock()
            child = self.engine.run(m.cid)
        child.stop()

    def halt_all(self):
        for j in self.jobs.active():
            self.jobs.stop(j)
        for m in self.active():
            self.halt(m, alone=False)

    def halt_one(self, cid):
        if cid in self.members:
            self.halt(self.members[cid])
        elif cid in self.jobs.all:
            self.jobs.stop(self.jobs.all[cid], alone=True)

    def close(self):
        """The chat is going away."""
        with self.lock:
            self.closed = True
            if self.timer:
                self.timer.cancel()
        self.jobs.close()

    def settle(self):
        """The chat stays after all. What ended meanwhile is told now, and those that wait get their turn."""
        with self.lock:
            self.closed = False
            self.jobs.settle()
            for m in list(self.members.values()):
                if m.missed:
                    (*how, stopped, sent), m.missed = m.missed, None
                    if sent or stopped or how[1]:
                        self._ended(m, *how, stopped, sent)
                    else:  # it was just starting
                        m.state = "waiting"
                        m.over.clear()
            self.fill()
            self.knock()

    # ---------------------------------------------------------------- the work

    def fill(self):
        """Start those that wait, as far as the limit allows."""
        with self.lock:
            busy = sum(m.state in ("starting", "working") for m in self.members.values())
            for m in self.members.values():
                if busy >= agents_at_once(self.engine.settings) or self.closed:
                    break
                if m.state == "waiting":
                    m.state, busy, m.began = "starting", busy + 1, time.time()
                    threading.Thread(target=self._work, args=(m,), daemon=True).start()
                    self._show(m)
            self.engine.changed(self.run.cid)

    def _show(self, m, state=None, **data):
        if m.item and self.store.chat(m.cid):
            self.run.change(m.item, agent=state or m.state, **data)

    def _work(self, m):
        engine, cid = self.engine, m.cid
        text, wrong, note, stopped, sent, since, child = "", None, "", False, False, 0, None
        try:
            child = engine.run(cid)
            if m.mode in BACK and not m.kept:
                engine.box.give_copy(self.run.cid, cid, *([m.item["data"]["files"]] if m.mode == "picked" else []))
            with self.lock:
                if m.texts and not m.by and not self.closed:
                    since = max([i["id"] for i in self.store.items(cid)], default=0)
                    child.send(("" if m.fresh or m.kept else AGAIN.get(m.mode, "")) + "\n\n".join(m.texts))
                    m.texts, m.fresh, m.state, sent, m.kept = [], False, "working", True, m.kept and m.mode in BACK
                    self._show(m, began=time.time())
            while m.state == "working":
                with self.lock:  # between two turns that follow each other it looks idle, but not with the lock
                    if child.state == "idle":
                        break
                time.sleep(0.2)
            stopped = child.cancel.is_set() or bool(m.by)
            text, wrong = child.outcome(since, stopped)
            if m.mode in BACK and sent and self.store.chat(cid) and not child.closing:
                note = "\n\n[%s]" % self._take(m)
        except SandboxError as e:
            wrong = str(e)
        except Exception as e:
            log.exception("subagent %s", cid)
            wrong = "Something went wrong inside Qubane: %s: %s" % (type(e).__name__, e)
        finally:
            try:
                if m.mode in APART and not m.kept and not (child and child.closing):  # it goes on with them
                    engine.box.drop_files(cid)
                engine.browsers.close(cid)
            except SandboxError:
                pass  # such as files that are open elsewhere. They go when the chat does
            except Exception:
                log.exception("cleaning up after subagent %s", cid)
            surely(self, self._ended, m, text, None if stopped else wrong, note, stopped, sent)
            surely(self, self.fill)
            surely(self, self.knock)

    def _take(self, m):
        """Bring back the files of one with a workspace of its own. If that fails, its container stays, so nothing is lost."""
        try:
            where, gone, closed = self.engine.box.take_back(m.cid, self.run.cid, m.title)
            m.kept = bool(closed)
            return ("It isn't known which files it made or changed, so all of its files are in %s." % where if gone is None and where else "It has no files that could be brought back." if gone is None else "The files it made or changed are in %s." % where if where else "It made or changed nothing that could be brought back." if closed else "It didn't make or change any files.") + (
                " These can't be read, and are still only in its own: %s. If they matter, send it a message to make them readable. They come when it's done." % ", ".join(closed) if closed else "") + (" It deleted these in its copy, but they are still in your workspace: %s." % ", ".join(gone) if gone else "")
        except SandboxError as e:
            m.kept = True
            return "The files it made or changed couldn't be copied to your workspace: %s They are still in its own. Send it a message, and it's tried again when it's done." % (str(e).rstrip(". ") + ".")

    def _leave(self, m):
        """What is left of one that was working when Qubane was closed."""
        try:
            if os.path.exists(self.engine.box._dir(m.cid)):
                if m.mode in BACK and not m.fresh:
                    self.run.add_pending([{"type": "text", "agent": m.cid, "text": "[About the subagent %s: %s]" % (m.called(), self._take(m))}])
                if not m.kept and m.state not in ACTIVE:
                    self.engine.box.drop_files(m.cid)
        except SandboxError:
            pass
        except Exception:
            log.exception("cleaning up after subagent %s", m.cid)

    def _ended(self, m, text, wrong, note, stopped=True, sent=True):
        if self.closed or not self.store.chat(self.run.cid) or self.members.get(m.cid) is not m:
            m.state, m.missed = "stopped", (text, wrong, note, stopped, sent)
            m.over.set()
            return
        state, m.ended = "stopped" if stopped else "failed" if wrong else "done", time.time()
        m.last = ("Its last words: %s" % text if text else "It hadn't said anything yet.") + note
        if m.by != "claude":  # else the call that stopped it says so
            said = ("was stopped by the user. " + m.last if stopped else "ended with an error: %s\n\n%s\n\nWith a message it goes on." % (wrong, m.last) if wrong
                    else "is done. Its last message:]\n\n%s%s\n\n[End of its message" % (text or "(it said nothing)", note))
            said = "[The subagent %s %s]" % (m.called(), said)
            if m.said != said:  # else only the rest couldn't be saved
                self.run.add_pending([dict({"type": "text", "agent": m.cid, "text": said}, **({} if stopped and not (m.alone and m.by and self.store.chat(self.run.cid)["persistent"]) else {"wake": True}))])
                m.said = said
                if m.item:
                    m.item["data"]["said"] = m.item["data"].get("said", []) + [said]  # to be told again when you go back to before it
        self._show(m, state, result=text or None, trouble=wrong, took=round(m.ended - m.item["data"]["began"], 1) if m.item and m.item["data"].get("began") else 0)
        by, m.by, m.state, m.said = m.by, None, state, None
        m.over.set()
        if m.texts and (sent or by and len(m.texts) > m.fresh):  # a message that came at the very end, or after it was stopped. Not after an error at the start: that would only come again
            m.state = "waiting"
            m.over.clear()
            with contextlib.suppress(sqlite3.Error):  # it starts soon, and that is shown too
                self._show(m)

    def look(self):
        """A chat in persistent mode that waits for a subagent hears of it when nothing comes from there, or it would wait for ever."""
        with self.lock:
            run, chat = self.run, self.store.chat(self.run.cid)
            if self.closed or run.state != "idle" or run.halted or not chat or not chat["persistent"]:
                return
            now, silent = time.time(), []
            for m in self.active():
                if m.state == "waiting":
                    continue
                last = self.store.items(m.cid)[-1:]
                sign = max([m.began] + [i["created"] + (i["data"].get("seconds") or 0) for i in last])
                if sign > m.sign:
                    m.sign, m.asked = sign, 0
                if now - max(sign, m.sign) > SILENT * 2 ** min(m.asked, 4):
                    m.asked += 1
                    silent.append("%s Nothing new has come from it for %s." % (self._output(m), spell(now - max(sign, m.sign))))
            if silent:
                run.add_pending([{"type": "text", "wake": True, "text": "[This may be stuck:]\n\n%s\n\n[If it is, stop it with background, and start it anew or do its work yourself. If it just takes long, call `finish` with the reason waiting.]" % "\n\n".join(silent)}])
                run._start()

    def knock(self):
        """The model goes on with the results when its turn is over: when all are there, or when one has waited for long."""
        with self.lock:
            run = self.run
            if self.closed or run.state != "idle" or run.halted or not self.store.chat(run.cid):
                return
            results = [b["agent"] for b in run.pending() if b.get("wake") and b.get("agent")]
            if any(n in self.jobs.all for n in results):  # a command that ended is told at once
                return run._start()
            there = [self.members[n].ended or 0 for n in results if n in self.members]
            if not there:
                return
            waited = time.time() - min(there)
            if self.active() and waited < HOLD:
                if not self.timer or not self.timer.is_alive() or self.timer is threading.current_thread():
                    self.timer = threading.Timer(HOLD - waited + 0.5, self.knock)
                    self.timer.daemon = True
                    self.timer.start()
                return
            run._start()
