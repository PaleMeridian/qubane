"""Scheduled tasks: messages that are sent to the model by themselves, once or again and again.

A task belongs to the chat it was made in, and runs there or, if you want, in a new chat each time. It only runs
while Qubane does. One that was missed runs once when Qubane is back, unless it's too late by then: that's a setting,
and each task can have its own."""

import contextlib
import json
import logging
import re
import secrets
import threading
import time

from .sandbox import SandboxError

log = logging.getLogger("qubane")
MOST_ACTIVE, KEPT = 50, 200  # active tasks of one chat; ended ones that are still shown
MONTHS = {m: n for n, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
DAYS = {d: n for n, d in enumerate("sun mon tue wed thu fri sat".split())}
FIELDS = (("minute", 0, 59, {}), ("hour", 0, 23, {}), ("day of the month", 1, 31, {}), ("month", 1, 12, MONTHS), ("day of the week", 0, 7, DAYS))


def cron(text):
    """The five fields of a schedule as sets of numbers, and whether both kinds of days are limited."""
    parts = text.split()
    if len(parts) != 5:
        raise SandboxError("A cron schedule has five parts: minute, hour, day of the month, month, day of the week. Such as 30 8 * * 1-5.")
    sets = []
    for part, (what, low, high, names) in zip(parts, FIELDS):
        found = set()
        for piece in part.lower().split(","):
            m = re.fullmatch(r"(\*|(\w+)(?:-(\w+))?)(?:/(\d{1,4}))?", piece)
            try:
                number = lambda t: names[t] if t in names else int(t)
                first, last = (low, high) if m.group(1) == "*" else (number(m.group(2)), number(m.group(3) or m.group(2)))
                step = int(m.group(4) or 1)
                if m.group(4) and m.group(1) != "*" and not m.group(3):
                    last = high
                if not low <= first <= last <= high or not step:
                    raise ValueError
            except (AttributeError, ValueError):
                raise SandboxError("The %s in the cron schedule can't be read: %s" % (what, piece))
            found |= set(range(first, last + 1, step))
        sets.append(found)
    if 7 in sets[4]:
        sets[4] = sets[4] - {7} | {0}
    return sets, not parts[2].startswith("*") and not parts[4].startswith("*")


def next_cron(text, after):
    """The first moment after this one, in the PC's time zone. None: there won't be one."""
    (minutes, hours, days, months, weekdays), either = cron(text)
    t = time.localtime(after)
    for n in range(366 * 9):  # 29 February can be eight years away
        day = time.localtime(time.mktime((t.tm_year, t.tm_mon, t.tm_mday + n, 12, 0, 0, 0, 0, -1)))
        by_date, by_day = day.tm_mday in days, (day.tm_wday + 1) % 7 in weekdays
        if day.tm_mon not in months or not (by_date or by_day if either else by_date and by_day):
            continue
        for hour in sorted(hours):
            if n == 0 and hour < t.tm_hour:
                continue
            for minute in sorted(minutes):
                at = time.mktime((day.tm_year, day.tm_mon, day.tm_mday, hour, minute, 0, 0, 0, -1))
                if at > after and time.localtime(at)[:5] != t[:5]:
                    return at
    return None


def moment(text):
    """A local date and time as the model or the page writes it."""
    text = str(text).strip().replace("T", " ")
    for form in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        with contextlib.suppress(ValueError, OverflowError):
            return time.mktime(time.strptime(text, form))
    raise SandboxError("That time can't be read: %s. Write the PC's local time like 2026-12-31 09:00." % text[:60])


def clock(at):
    return time.strftime("%a %Y-%m-%d %H:%M", time.localtime(at))


def when(at, now=None):
    """A moment as people say it, with the day when it isn't today."""
    now = time.time() if now is None else now
    t = time.localtime(at)
    day = "" if t[:3] == time.localtime(now)[:3] else time.strftime("on %A ", t) if at - now < 6 * 86400 else "on %d %s " % (t.tm_mday, time.strftime("%B", t))
    return day + time.strftime("at %H:%M", t)


def span(seconds):
    n = max(0, round(seconds))
    for size, name in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if n >= size:
            whole, rest = divmod(n, size)
            less = {86400: (3600, "h"), 3600: (60, "min")}.get(size)
            rest = rest // less[0] if less else 0
            return "%d %s%s" % (whole, name + ("s" if whole > 1 else ""), " %d %s" % (rest, less[1]) if rest else "")
    return "%d seconds" % n


class Schedule:
    def __init__(self, engine):
        self.engine, self.store, self.settings = engine, engine.store, engine.settings
        self.lock, self.wake, self.stop = threading.RLock(), threading.Event(), threading.Event()
        self.waiting = set()  # tasks that are due, but whose chat is busy

    # ---------------------------------------------------------------- what there is

    def shown(self):
        """For the page: everything planned, and what has ended."""
        titles = {c["id"]: c["title"] for c in self.store.chats()}
        out = []
        for t in self.store.tasks():
            out.append(dict({k: t[k] for k in ("id", "chat", "name", "prompt", "at", "every", "cron", "by", "late", "state", "next", "last", "runs", "note", "made", "ended")}, fresh=bool(t["fresh"]), frozen=bool(t["frozen"]),
                            title=titles.get(t["chat"], ""), last_chat=t["last_chat"] if t["last_chat"] in titles else "", waits=t["id"] in self.waiting))
        return out

    def told(self, t):
        """One task in words, for the model."""
        when = "every %s" % span(t["every"] * 60) if t["every"] else "on the schedule %s" % t["cron"] if t["cron"] else "once"
        state = {"active": "next run %s" % clock(t["next"]) if t["next"] else "", "paused": "paused by the user", "done": "ended", "missed": "missed"}[t["state"]]
        return "%s (id %s): %s, %s%s%s" % (json.dumps(t["name"], ensure_ascii=False), t["id"], when, state, ", in a new chat each time" if t["fresh"] else "", ", frozen" if t["frozen"] else "")

    def changed(self):
        self.wake.set()
        with self.engine.bus.lock:
            self.engine.bus.send({"type": "tasks", "chat": None, "tasks": self.shown()})

    def get(self, tid):
        t = next(iter(self.store.tasks(id=tid)), None)
        if not t:
            raise SandboxError("That task isn't there any more.")
        return t

    # ---------------------------------------------------------------- making and changing them

    def _timing(self, given, now):
        """at, every and cron from what was given, and the first run. Exactly one of them is used."""
        kinds = [k for k in ("minutes", "at", "every", "cron") if given.get(k) not in (None, "")]
        if len(kinds) != 1:
            raise SandboxError("Give exactly one of minutes, at, every or cron.")
        kind, value = kinds[0], given[kinds[0]]
        if kind in ("minutes", "every") and (not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 527040):
            raise SandboxError("%s must be between 1 and 527040 (a year)." % kind)
        if kind == "minutes":
            return {"at": now + value * 60, "every": None, "cron": None, "next": now + value * 60}
        if kind == "at":
            at = moment(value)
            if at <= now - 60:
                raise SandboxError("%s is in the past. It is %s now." % (clock(at), clock(now)))
            return {"at": at, "every": None, "cron": None, "next": at}
        if kind == "every":
            return {"at": None, "every": value, "cron": None, "next": now + value * 60}
        value = " ".join(str(value).split())
        first = next_cron(value, now)
        if not first:
            raise SandboxError("That schedule never comes.")
        return {"at": None, "every": None, "cron": value, "next": first}

    @staticmethod
    def _texts(given, old=None):
        out = {}
        for key, most in (("name", 80), ("prompt", 20000)):
            if key in given or not old:
                text = str(given.get(key) or "").strip()
                text = " ".join(text.split()) if key == "name" else text
                if not text:
                    raise SandboxError("The task needs a %s." % key)
                if len(text) > most:
                    raise SandboxError("The %s can be up to %d characters." % (key, most))
                out[key] = text
        return out

    def make(self, cid, given, by):
        with self.lock:
            chat = self.engine.box.chat(cid)
            if chat["parent"]:
                raise SandboxError("A subagent can't have scheduled tasks.")
            if len(self.store.tasks(chat=cid, state="active")) >= MOST_ACTIVE:
                raise SandboxError("This chat has %d active tasks already. Delete some first." % MOST_ACTIVE)
            now, tid = time.time(), secrets.token_hex(3)
            values = dict(self._texts(given), **self._timing(given, now))
            self.store.add_task(id=tid, chat=cid, by=by, state="active", made=now, fresh=int(bool(given.get("new_chat"))), frozen=int(bool(given.get("frozen"))), late=self._late(given.get("late")), **values)
        self.changed()
        return self.get(tid)

    @staticmethod
    def _late(value):
        if value is None:
            return None
        if not isinstance(value, int) or isinstance(value, bool) or not -2 <= value <= 366 * 86400:
            raise SandboxError("How late a task may run must be a number of seconds.")
        return value

    def edit(self, tid, given):
        """given: only what is different. A new time also brings back a task that has ended."""
        with self.lock:
            t, now = self.get(tid), time.time()
            values = self._texts(given, t)
            for key, name in (("new_chat", "fresh"), ("frozen", "frozen")):
                if key in given:
                    values[name] = int(bool(given[key]))
            if "late" in given:
                values["late"] = self._late(given["late"])
            if "chat" in given and given["chat"] != t["chat"]:
                raise SandboxError("A task stays with its chat.")
            if any(given.get(k) not in (None, "") for k in ("minutes", "at", "every", "cron")):
                values.update(self._timing(given, now), ended=None, note="")
                if t["state"] in ("done", "missed"):
                    values["state"] = "active"
            if "paused" in given and t["state"] in ("active", "paused"):
                values["state"] = "paused" if given["paused"] else "active"
                if not given["paused"] and t["state"] == "paused":
                    if t["at"] and t["at"] <= now and "next" not in values:
                        raise SandboxError("Its time has passed. Give it a new one.")
                    values.setdefault("next", t["next"] if (t["next"] or 0) > now else self._after(t, now) or t["next"])
            self.store.set_task(tid, **values)
            self.waiting.discard(tid)
        self.changed()
        return self.get(tid)

    def delete(self, tid):
        with self.lock:
            t = self.get(tid)
            self.store.delete_task(tid)
            self._over(t)
            self.waiting.discard(tid)
        self.changed()

    def _over(self, t, following=None):
        """This task has ended, or is gone. It kept its chat's files, so the days until they're deleted start now."""
        if not following and t["state"] in ("active", "paused") and self.store.chat(t["chat"]):
            self.store.update(t["chat"], used=time.time())

    def clear(self):
        """Forget the ended ones."""
        with self.lock:
            for t in self.store.tasks():
                if t["state"] in ("done", "missed"):
                    self.store.delete_task(t["id"])
        self.changed()

    def for_claude(self, cid, given):
        """The tool. The model reaches the tasks of its own chat only, and can't touch frozen ones."""
        now, what = time.time(), given["action"]
        its = {k: v for k, v in given.items() if k not in ("action", "id")}
        here = "It is %s now." % clock(now)
        if what == "list":
            tasks = [t for t in self.store.tasks(chat=cid) if t["state"] in ("active", "paused")]
            return "\n".join([here] + ["- " + self.told(t) for t in tasks] + ([] if tasks else ["No tasks are planned in this chat."])), {}
        if what == "create":
            t = self.make(cid, its, "claude")
            return "Planned: %s. %s" % (self.told(t), here), {"task": t["id"], "planned": self._short(t)}
        t = next((t for t in self.store.tasks(chat=cid) if t["id"] == given.get("id")), None)
        if not t:
            raise SandboxError("There is no task with that id in this chat. Use list to see them.")
        if t["frozen"]:
            raise SandboxError("This task is frozen, so only the user can change or delete it.")
        if what == "delete":
            self.delete(t["id"])
            return "Deleted: %s" % json.dumps(t["name"], ensure_ascii=False), {"planned": t["name"]}
        if not its:
            raise SandboxError("Say what should be different.")
        t = self.edit(t["id"], its)
        if "prompt" in its:  # those are its words now, not yours
            self.store.set_task(t["id"], by="claude")
            self.changed()
            t = self.get(t["id"])
        return "Changed: %s. %s" % (self.told(t), here), {"task": t["id"], "planned": self._short(t)}

    @staticmethod
    def _short(t):
        return "%s, %s" % (t["name"], "every " + span(t["every"] * 60) if t["every"] else "next " + clock(t["next"]) if t["cron"] else clock(t["next"]))

    # ---------------------------------------------------------------- running them

    def _after(self, t, now):
        """The next run of a task that repeats, after this moment."""
        if t["cron"]:
            at = next_cron(t["cron"], now)
            if at and t["next"] and time.localtime(at)[:5] == time.localtime(t["next"])[:5]:  # when the clocks go back, the same time comes twice. It may have run late
                at = next_cron(t["cron"], at)
            return at
        if t["every"]:
            step, last = t["every"] * 60, t["next"] or now
            return last + (int(max(0, now - last) // step) + 1) * step
        return None

    def set_back(self, now):
        """The clock was ahead, and is right again. What ran meanwhile would wait until the time it had then."""
        with self.lock:
            for t in self.store.tasks(state="active"):
                if (t["every"] or t["cron"]) and max(t["last"] or 0, t["made"]) > now + 3600:
                    self.store.set_task(t["id"], next=self._after(dict(t, next=None), now))
        self.changed()

    def run_forever(self):
        while not self.stop.is_set():
            try:
                pause = self.look(time.time())
            except Exception:
                log.exception("scheduled tasks")
                pause = 5
            self.wake.wait(pause)
            self.wake.clear()

    def look(self, now):
        """Start what is due. Returns how many seconds nothing will be."""
        active = [t for t in self.store.tasks(state="active") if t["next"]]
        for t in sorted((t for t in active if t["next"] <= now), key=lambda t: t["next"]):
            self._due(t["id"], now)
        times = [t["next"] - now for t in active if t["next"] > now]
        return min([20.0] + [max(0.05, s) for s in times] + ([1.0] if any(t["next"] <= now for t in active) else []))  # not longer: the PC may sleep, and its clock can be set

    def _due(self, tid, now, by_hand=False):
        with self.lock:
            t = next(iter(self.store.tasks(id=tid)), None)
            if not t or not by_hand and (t["state"] != "active" or t["next"] > now):
                return
            busy = t["last_chat"] if t["fresh"] else t["chat"]
            late = 0 if by_hand else now - t["next"]
            rule = t["late"] if t["late"] is not None else -1 if self.settings.late_tasks == "run" else -2
            most = self.settings.late_seconds if rule == -2 else rule
            following = self._after(t, now)
            if not by_hand and most >= 0 and late > max(most, 5):  # a few seconds are never late
                note = "Not run: it was %s late." % span(late)
                self.waiting.discard(tid)
                self.store.set_task(tid, note="%s, due %s" % (note[:-1], clock(t["next"])) + ".", **({"next": following} if following else {"state": "missed", "ended": now, "next": None}))
                self._over(t, following)
                self._tidy()
                return self.changed()
            if busy and self.store.chat(busy) and self.engine.run(busy).state != "idle":
                if by_hand:
                    raise SandboxError("Its chat is working right now. Try again when it's done.")
                if tid not in self.waiting:
                    self.waiting.add(tid)
                    self.changed()
                return
            self.waiting.discard(tid)
            # Before it starts, so that it doesn't run twice if Qubane ends just now.
            self.store.set_task(tid, last=now, runs=t["runs"] + 1, note="It ran %s late." % span(late) if late >= 60 else "",
                                **({} if by_hand and (following or t["state"] != "active") else {"next": following} if following else {"state": "done", "ended": now, "next": None}))
            self._over(t, following)
        try:
            where = self._start(t, late)
            self.store.set_task(tid, last_chat=where)
        except Exception as e:  # also a full disk
            if not isinstance(e, SandboxError):
                log.exception("the task %s could not start", tid)
            with contextlib.suppress(Exception):
                self.store.set_task(tid, note="It could not start: %s" % e)
        with self.lock:
            self._tidy()
        self.changed()

    def failed(self, tid, text):
        """The turn that a task began ended with an error."""
        with self.lock:
            if self.store.tasks(id=tid):
                self.store.set_task(tid, note="The last run ended with an error: " + text[:300])
        self.changed()

    def _start(self, t, late):
        info = {"id": t["id"], "name": t["name"], "by": t["by"], "late": round(late) if late >= 60 else 0, "due": t["next"] or time.time()}
        where = self.engine.copy_chat(t["chat"], t["name"]) if t["fresh"] else t["chat"]
        self.engine.run(where).send(t["prompt"], task=dict(info, source=t["chat"] if t["fresh"] else ""))
        return where

    def run_now(self, tid):
        self.get(tid)
        self._due(tid, time.time(), by_hand=True)

    def _tidy(self):
        ended = [t for t in self.store.tasks() if t["state"] in ("done", "missed")]
        for t in sorted(ended, key=lambda t: t["ended"] or 0)[:-KEPT]:
            self.store.delete_task(t["id"])
