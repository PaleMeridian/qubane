"""Shell commands that run in the background, while the chat that started them goes on."""

import json
import logging
import sqlite3
import threading
import time

from . import tools as T
from .sandbox import SandboxError

log = logging.getLogger("qubane")

MOST = 20           # commands of one chat at the same time
DAY = 86400         # seconds after which one is stopped, unless its call says otherwise
TOLD = 3000         # characters of its output that the model gets when it ends
KEPT = 10000        # and when it asks
SHOWN = 100000      # and what the page gets while it runs
AGAIN = 5           # seconds until something is saved again that couldn't be


def spell(seconds):
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return "%dh %dm" % (h, m) if h else "%dm %ds" % (m, s) if m else "%ds" % s


def surely(team, do, *args):
    """How something ended must not get lost, or others would wait for it for ever. When it can't be saved, such as on a full
    disk, it's tried again until it can."""
    while True:
        try:
            with team.lock:
                return do(*args)
        except sqlite3.Error as e:
            log.warning("chat %s: the end of something in the background can't be saved now: %s", team.run.cid, e)
        if team.engine.closing.wait(AGAIN):
            return None


class Job:
    def __init__(self, n, command, item, state="running", began=0, about=""):
        self.about = about
        self.id, self.command, self.item, self.state, self.began = n, command, item, state, began
        self.tail, self.total, self.code, self.why, self.took = "", 0, None, "", 0
        self.cancel, self.by, self.quick, self.over, self.alone = threading.Event(), None, False, threading.Event(), False
        self.missed, self.told = None, False  # how it ended while the chat was being deleted, and whether the model knows

    def called(self):
        line = " ".join(self.command.split())
        return "%s (%s)" % (self.id, json.dumps(line if len(line) <= 80 else line[:80] + "...", ensure_ascii=False))

    def how(self):
        if self.state == "running":
            return "has been running for %s" % spell(time.time() - self.began)
        return "%s after %s" % (self.why, spell(self.took))

    def said(self, most):
        text = self.tail[-most:].strip("\n")
        if not text:
            return "No output%s." % (" yet" if self.state == "running" else "")
        return "%s:\n\n%s\n\n[End of the output]" % ("The last %d of %d characters of its output" % (most, self.total) if self.total > most else "Its output", text)


class Jobs:
    """The background commands of one chat. The bus lock guards everything in here."""

    def __init__(self, team):
        self.team, self.run, self.lock, self.all = team, team.run, team.lock, {}
        for i in self.run.store.items(self.run.cid):
            d = i["data"]
            if not d.get("job"):
                continue
            j = self.all[d["job"]] = Job(d["job"], d["input"]["command"], i, d["job_state"], d.get("began", 0), d["input"].get("about", ""))
            j.tail, j.total, j.took, j.why = (d.get("output") or "")[-KEPT:], len(d.get("output") or ""), d.get("took") or 0, d.get("why") or "ended"
            j.over.set()
            if j.state == "running":  # Qubane was closed in the middle of it
                j.state, j.why, j.took = "stopped", "was stopped", 0
                text = "[Qubane was closed while your background command %s ran, so it was stopped, or runs on without you hearing of it.]" % j.called()
                d.update(job_state="stopped", why=j.why, said=d.get("said", []) + [text])
                self.run.store.save_item(i)
                goes_on = self.run.engine.starting and self.run.engine.goes_on(self.run.store.chat(self.run.cid))  # it was to go on when this ended
                self.team.left = self.team.left or goes_on
                self.run.add_pending([dict({"type": "text", "agent": j.id, "text": text}, **({"wake": True} if goes_on else {}))])

    def active(self):
        return [j for j in self.all.values() if j.state == "running"]

    def start(self, item, given, where):
        """Returns what the model is told, and the extra data for the page. A command that ends at once is answered like any other."""
        run = self.run
        with self.lock:
            if len(self.active()) >= MOST:
                raise T.Failed("%d commands run in the background already. Stop one first." % MOST)
            j = Job("cmd%d" % (1 + max((int(n[3:]) for n in self.all), default=0)), given["command"], item, began=time.time(), about=given.get("about", ""))
            j.quick = True
            self.all[j.id] = j
            run.change(item, job=j.id, job_state="running", began=j.began)
        threading.Thread(target=self._work, args=(j, given, where), daemon=True).start()
        for _ in range(12):
            if j.over.wait(0.1) or run.cancel.is_set():
                break
        with self.lock:
            j.quick = False
            run.engine.changed(run.cid)
            if j.over.is_set():
                return "[It has already ended: it %s.]\n%s" % (j.how(), j.said(run.settings.max_output_chars)), {}
        return "It runs in the background as %s. You hear when it ends. The tool background shows its output so far, and stops it." % j.id, {}

    def _work(self, j, given, where):
        run, result, wrong = self.run, None, None

        def on_output(text):
            with self.lock:
                room = SHOWN - j.total
                j.tail, j.total = (j.tail + text)[-max(KEPT, run.settings.max_output_chars):], j.total + len(text)
                if room > 0 and not self.team.closed:
                    run.append(j.item, text[:room], "output")
        try:
            result = run.box.run(where, given["command"], cwd=given.get("folder", "/workspace"), timeout=given.get("seconds") or DAY, on_output=on_output, cancel=j.cancel)
            run.engine.count(where)
        except SandboxError as e:
            wrong = str(e)
        except Exception as e:
            log.exception("background command in chat %s", run.cid)
            wrong = "Something went wrong inside Qubane: %s: %s" % (type(e).__name__, e)
        surely(self.team, self._ended, j, result or {}, wrong)
        surely(self.team, self.team.knock)

    def _ended(self, j, result, wrong):
        run = self.run
        j.took, j.code = j.took or time.time() - j.began, result.get("exit_code")
        stopped = bool(result.get("cancelled") or result.get("container_stopped"))
        j.state = "stopped" if stopped or result.get("timed_out") else "failed" if wrong or j.code else "done"
        j.why = "could not run: %s It ended" % wrong if wrong and not result else "was stopped by the user" if result.get("cancelled") and j.by != "claude" else "was stopped" if result.get("cancelled") \
            else "ended because the container was stopped," if result.get("container_stopped") else "was stopped, because that was its longest time," if result.get("timed_out") else "ended with exit code %s" % j.code
        if result.get("blocked"):
            j.why += ". " + result["blocked"].rstrip(".")
        if result.get("out_of_memory"):
            j.why += ". " + result["out_of_memory"].rstrip(".")
        if self.team.closed or not run.store.chat(run.cid) or self.all.get(j.id) is not j:
            j.missed = result, wrong
            return j.over.set()
        data = {"job_state": j.state, "took": round(j.took, 1), "why": j.why, "exit_code": j.code or 0, **({"out_of_memory": result["out_of_memory"]} if result.get("out_of_memory") else {})}
        if not j.quick and j.by != "claude" and not j.told:  # else the call that waits for it says so
            text = "[Your background command %s %s.]\n%s" % (j.called(), j.how(), j.said(TOLD))
            data["said"] = j.item["data"].get("said", []) + [text]  # to be told again when you go back to before it
            run.add_pending([dict({"type": "text", "agent": j.id, "text": text}, **({} if stopped and not (j.alone and run.chat()["persistent"]) else {"wake": True}))])
            j.told = True  # also when the rest can't be saved now
        run.change(j.item, **data)
        j.over.set()
        run.engine.changed(run.cid)

    def stop(self, j, by="user", alone=False):
        """alone: you stopped just this one, so in persistent mode the chat goes on without it."""
        with self.lock:
            j.by, j.alone = j.by or by, alone
        j.cancel.set()

    def settle(self):
        """The chat stays after all, but its commands were stopped."""
        for j in list(self.all.values()):
            if j.missed:
                missed, j.missed = j.missed, None
                self._ended(j, *missed)

    def close(self):
        for j in self.active():
            j.cancel.set()
