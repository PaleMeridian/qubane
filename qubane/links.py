"""All connections to models together: which ones there are, whose model is meant by a name, and the lists of their models.

A model's name starts with its connection, such as openai:gpt-6.2-sol. Without one it means Claude Code."""

import concurrent.futures
import datetime
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.parse

from .grok import Grok
from .llm import CLAUDE_MODELS, Anthropic, ModelError, newest
from .openai import ChatGPT, OpenAI
from .prices import cost
from .program import Program
from .sandbox import SandboxError
from .schedule import when
from .settings import CACHES

log = logging.getLogger("qubane")
USUAL = ("claude", "anthropic")  # those with the models above, as long as their own list isn't known
PLANS = ("claude", "grok", "antigravity")  # those that tell how much of a plan is used
KINDS = {"anthropic": Anthropic, "openai": OpenAI}
UNKNOWN, KNOWN = 128000, re.compile(r"claude|gpt-[5-9]|gemini|grok", re.I)  # tokens, and models that hold more


LIMITED = ("anthropic", "openai")  # those that can have a spending limit, because their prices are known
ASKED = 3600  # seconds until a plan that is used up is asked again when it starts again


def period(every, now):
    """The day, week or month that this moment is in: its first day, and the moment when the next one begins."""
    today = datetime.date.fromtimestamp(now)
    first = today - datetime.timedelta(today.weekday()) if every == "week" else today.replace(day=1) if every == "month" else today
    after = (first + datetime.timedelta(32)).replace(day=1) if every == "month" else first + datetime.timedelta(7 if every == "week" else 1)
    return first.isoformat(), time.mktime(after.timetuple())


def dollars(n):
    return "$%d" % n if n == int(n) else "$%.2f" % n


def full_until(windows, model, now):
    """When a plan starts again: when the last of its full windows does. None when none is full, or when it isn't clear which one it is."""
    ends = {}
    for name, w in windows.items():
        only = re.search("opus|sonnet|haiku|fable", name)
        if name != "overage" and (w.get("utilization") or 0) >= 0.99 and (w.get("resets_at") or 0) > now and (not only or only.group() in model):
            group = name.rpartition(", ")[0]  # Antigravity has several plans in one
            ends[group] = max(ends.get(group, 0), w["resets_at"])
    return ends.popitem()[1] if len(ends) == 1 else None


def called_after(url):
    return urllib.parse.urlsplit(url).netloc.rpartition("@")[2]


class Links:
    def __init__(self, settings, box=None, claude=None):
        self.settings, self.on_change = settings, lambda: None
        self.on_signed = lambda name: None  # you signed in to this connection, or gave a key that works
        self.all = {"chatgpt": ChatGPT(settings)}  # in the order of the page
        if claude:
            self.all["claude"] = claude
        if box is not None and hasattr(box, "_docker"):
            from .antigravity import Antigravity
            from .claude_code import ClaudeCode
            self.all["claude"] = ClaudeCode(settings, box, lambda signed=False: self._changed("claude", signed))
            self.all["antigravity"] = Antigravity(settings, box, lambda signed=False: self._changed("antigravity", signed))
            self.all["antigravity"].on_size = lambda model, size: self._size("antigravity", model, size)
        for kind in (Grok, OpenAI, Anthropic):
            self.all[kind.id] = kind(settings)
        for service in settings.services:
            self.all[service["id"]] = KINDS[service["kind"]](settings, service)
        for link in self.all.values():
            self._informed(link)
        for name in ("chatgpt", "grok"):
            self.all[name].on_change = lambda: self.on_change()
        self.all["grok"].on_signed = self._grok_signed
        self.file, self.lock, self.busy = os.path.join(settings.data, "models.json"), threading.Lock(), {}
        self.problems = {}
        self.ended = {}  # programs whose sign-in was refused: {connection: what the page says}. They stay connected, because it can be a mistake
        self.store, self.on_spent = None, lambda: None  # where it's kept what replies cost. Set by the engine
        self.used_up = {}  # plans that were used up: {connection: {"at": when it was asked, "windows", "then": who waits for the answer}}
        try:
            with open(self.file, encoding="utf-8") as f:
                self.lists = {k: v for k, v in json.load(f).items() if k in self.all}
        except (OSError, ValueError, AttributeError):
            self.lists = {}

    def _informed(self, link):
        link.limits = lambda model: next((m for m in self.lists.get(link.id, ()) if m["id"] == model), {})

    # ---------------------------------------------------------------- other services that work like Anthropic's or OpenAI's

    def set_service(self, kind, name, url, key, sid=None, cache=None, context=None):
        """Add one, or change the one with this id. Returns its id."""
        before = next((s for s in self.settings.services if s["id"] == sid), None)
        new = dict(before or {}, id=sid or "other-" + secrets.token_hex(3), name=name or called_after(url), kind=kind, url=url, key=key, cache=cache or CACHES[kind][0], context=context)  # an id never comes back, because chats remember it
        self.settings.save({"services": [new if s["id"] == sid else s for s in self.settings.services] + ([] if before else [new])})
        link = KINDS[kind](self.settings, new)
        self._informed(link)
        self.all = {**self.all, new["id"]: link}  # a new one, because others may be going through the old one
        return new["id"]

    def remove_service(self, sid):
        gone, s = lambda m: self.split(m)[0] == sid if m else False, self.settings
        agents = [m for m in s.agent_models if not gone(m)]
        if gone(s.agent_models[0]):  # the default: then it's the chat's own model, and not the next one, which is perhaps another company's
            agents = [""] + [m for m in agents if m]
        s.save(dict({"services": [v for v in s.services if v["id"] != sid], "agent_models": agents}, **{name: "" for name in ("title_model", "web_model") if gone(getattr(s, name))}))
        self.all = {k: v for k, v in self.all.items() if k != sid}

    # ---------------------------------------------------------------- whose model it is

    def split(self, model):
        """(connection, its own name for the model)"""
        if not model:
            return "", ""
        found = re.match(r"(claude|chatgpt|grok|antigravity|anthropic|openai|other-[0-9a-f]{6}):(.+)", model)
        return (found.group(1), found.group(2)) if found else ("claude", model)

    def full(self, model):
        """The name as it is in the list of models."""
        return "%s:%s" % self.split(model) if model else ""

    def of(self, model):
        name, own = self.split(model)
        link = self.all.get(name)
        if not model:
            raise ModelError("not_connected", "No model is connected. Connect one in Settings.")
        if not link or not link.connected():
            raise ModelError("not_connected", "%s isn't connected. Connect it in Settings, or choose another model." % link.name if link else "The service of this model was removed. Choose another model.")
        return link, own

    def link(self, model):
        return self.all.get(self.split(model)[0])

    def limits(self, model):
        link, own = self.link(model), self.split(model)[1]
        return self._room(link, dict(link.limits(own), id=own)) if link else {}

    @staticmethod
    def _room(link, m):
        """How much a model holds, for a service that doesn't say: what you entered, or a careful guess for a model that isn't
        known. A chat that is summarized too late can't go on, and some servers drop its beginning without a word."""
        service = getattr(link, "service", None)
        if service and service.get("context"):
            return dict(m, context=service["context"])
        return dict(m, context=UNKNOWN) if service and not m.get("context") and not KNOWN.search(m["id"]) else m

    def called(self, model):
        return self.limits(model).get("name") or self.split(model)[1]

    def room(self, model):
        """How many tokens a chat with this model can have: your own setting, or less when the model takes in less."""
        return min(self.settings.context_tokens, self.limits(model).get("context") or self.settings.context_tokens)

    def direct(self, model):
        link = self.link(model)
        return bool(link and link.direct)

    # ---------------------------------------------------------------- asking

    def _known(self, link, work):
        try:
            return work()
        except ModelError as e:
            e.link = link
            raise

    def stream(self, body, session, compact=False, opened=None, steady=False):
        """steady: the requests follow each other without pauses for a person, so a short cache is enough."""
        link, own = self.of(body["model"])
        self._known(link, lambda: self._may_cost(link, own))
        body = dict(body, model=own)
        if link.direct:
            body.update(by=link.mark(own), called=self.called(link.id + ":" + own), steady=steady)
        who = link.identity()
        try:
            for event in link.stream(body, session, compact=compact, opened=opened):
                if event["type"] in ("message_delta", "spent"):
                    self._count(link, own, event.get("usage"))
                yield event
            self._signed(link)
            if link.id in self.problems:  # it works again
                threading.Thread(target=self.look, args=(link.id,), daemon=True).start()
        except ModelError as e:
            self._count(link, own, getattr(e, "used", None))
            self._signed(link, e, who)
            e.link = link
            if e.kind == "not_found_error" and self._replace(link.id, own):
                threading.Thread(target=self.on_change, daemon=True).start()
            if isinstance(link, Program) and link.over(e):
                e.kind = "authentication_error"  # some say it only in words
            elif isinstance(link, Program) and e.kind == "connection" and not link.connected():
                e.kind, e.args = "not_connected", ("You signed out of %s, so this ended. Connect it again in Settings, or choose another model." % link.name,)
            raise

    def _signed(self, link, e=None, who=None):
        """Something was asked, and this error came of it, or none. Does the sign-in to a company's program still count?"""
        if e is None:
            changed = self.ended.pop(link.id, None)
        else:  # who asked: you may have signed in anew meanwhile
            changed = isinstance(link, Program) and link.over(e) and link.identity() is who and self.ended.get(link.id) != link.explain(e)
            if changed:
                self.ended[link.id] = link.explain(e)
        if changed:
            threading.Thread(target=self.on_change, daemon=True).start()

    def mark(self, model):
        link, own = self.of(model)
        return link.mark(own)

    def interrupt(self, model, session):
        return self.of(model)[0].interrupt(session)

    def ask(self, model, system, text, timeout=60, most=200):
        """One question without a conversation. Returns the answer and what it used."""
        link, own = self.of(model)
        who = link.identity()
        self._known(link, lambda: self._may_cost(link, own))
        try:
            said, used = self._known(link, lambda: link.ask(own, system, text, timeout=timeout, most=most))
        except ModelError as e:
            self._count(link, own, getattr(e, "used", None))
            self._signed(link, e, who)
            raise
        self._count(link, own, used)
        self._signed(link)
        return said, used

    def explain(self, e):
        link = getattr(e, "link", None)
        return self._clean(link, link.explain(e)) if link else str(e)

    @staticmethod
    def _clean(link, text):
        """Without the key, in case a service repeats it in what it says."""
        have = getattr(link, "have", {})
        for key in (getattr(link, "key", ""), have.get("access_token"), have.get("refresh_token")):
            if key and len(key) >= 8:  # not such as "ollama", which stands in for a key and is also a word
                text = text.replace(key, "(your key)")
        return text

    def cost(self, model, usage):
        """In dollars. None for what your plan includes, and for prices that aren't known."""
        link = self.link(model)
        return cost(self.split(model)[1], usage) if link and link.paid and not link.account() else None

    # ---------------------------------------------------------------- spending limits, and plans that are used up

    def limit(self, link):
        """The spending limit of a connection, with what it has cost in this period. None without one."""
        most = getattr(self.settings, "limit_" + link.id) if link.id in LIMITED and not link.account() else 0
        if not most or not self.store:
            return None
        every = getattr(self.settings, "period_" + link.id)
        first, until = period(every, time.time())
        return {"dollars": most, "every": every, "spent": self.store.paid(link.id, first), "until": until}

    def _may_cost(self, link, own):
        """Before each request: is there something left of the spending limit?"""
        limit = self.limit(link)
        if not limit:
            return
        if cost(own, {}) is None:
            raise ModelError("unknown_price", "Qubane doesn't know the price of %s, so it can't count it for your spending limit. Choose another model, or remove the limit for the %s in Settings, under Connections." % (self.called(link.id + ":" + own), link.name))
        if limit["spent"] >= limit["dollars"]:
            e = ModelError("spending_limit", "Your spending limit for the %s is reached: %s a %s. It starts again %s. You can change it in Settings, under Connections." % (link.name, dollars(limit["dollars"]), limit["every"], when(limit["until"])), final=True)
            e.until = limit["until"]
            raise e

    def _count(self, link, own, usage):
        paid = self.cost(link.id + ":" + own, usage) if usage else None
        if paid and self.store:
            self.store.pay(link.id, datetime.date.today().isoformat(), paid)
            if self.limit(link):
                self.on_spent()

    def again(self, e, model, then):
        """When the plan starts again whose end this error is about, as far as that is known by now. It doesn't wait for an
        answer: then() is called when it becomes known. Nobody is asked more than once an hour, however often chats try."""
        link, now = getattr(e, "link", None), time.time()
        if not link or link.paid or e.kind != "rate_limit_error" and "limit" not in str(e).lower():
            return None
        if (e.after or 0) > 60:
            return now + e.after
        if link.id not in PLANS:
            return None
        with self.lock:
            last = self.used_up.setdefault(link.id, {"at": 0, "windows": {}, "then": None})
            until = full_until(last["windows"], self.split(model)[1], now)
            if last["then"] is not None:
                last["then"].append(then)
            elif now - last["at"] > ASKED:
                last.update(at=now, then=[then])
                threading.Thread(target=self._ask_when, args=(link, last), daemon=True).start()
        return until

    def _ask_when(self, link, last):
        windows = {}
        try:
            windows = link.usage()["windows"]
        except (ModelError, SandboxError) as e:
            log.info("%s doesn't tell when its plan starts again: %s", link.name, self._clean(link, str(e)))
        finally:
            with self.lock:
                last["windows"], waiting, last["then"] = windows, last["then"], None
        for then in waiting:
            then()

    def usage(self):
        """How much of each plan is used, for the connections that tell: [{"id", "name", "windows" or "problem"}]."""
        def one(link):
            try:
                return {"id": link.id, "name": link.name, "windows": link.usage()["windows"]}
            except (ModelError, SandboxError) as e:
                return {"id": link.id, "name": link.name, "windows": {}, "problem": self._clean(link, link.explain(e) if isinstance(e, ModelError) else str(e))}
        have = [link for name, link in self.all.items() if name in PLANS and link.connected()]
        if not have:
            return []
        with concurrent.futures.ThreadPoolExecutor(len(have)) as at_once:
            return list(at_once.map(one, have))

    # ---------------------------------------------------------------- the lists of models

    def models(self):
        """All models of all connections, with the names that chats use."""
        out = []
        for name, link in self.all.items():
            if link.connected():
                out += [dict({k: m[k] for k in ("name", "context", "efforts") if k in m}, id=name + ":" + m["id"], link=name) for m in (self._room(link, m) for m in self.lists.get(name) or (CLAUDE_MODELS if name in USUAL else ()))]
        return out

    def keep(self, name, models):
        with self.lock:
            self.lists[name] = models
            self.problems.pop(name, None)
            with open(self.file + ".new", "w", encoding="utf-8") as f:
                json.dump(self.lists, f)
            os.replace(self.file + ".new", self.file)

    def forget(self, name):
        with self.lock:
            self.lists.pop(name, None)
            self.problems.pop(name, None)
            self.ended.pop(name, None)
            self.used_up.pop(name, None)

    def known(self, model):
        """See that the list of this model's connection is there, for when it matters what is in it."""
        name = self.split(model)[0]
        if name in self.all and self.all[name].connected() and name not in self.lists:
            self.look(name)

    def look(self, name):
        """Get the list of one connection anew."""
        link = self.all.get(name)
        if not link:  # removed meanwhile
            return
        who = link.identity()
        try:
            models = link.models()
            if link.connected() and link.identity() == who and self.all.get(name) is link:  # not changed meanwhile
                before = {m["id"]: m["name"] for m in self.lists.get(name) or () if m.get("name")}
                self.keep(name, models)
                self._replace(name, names=before)
        except (ModelError, SandboxError) as e:
            if link.identity() != who or self.all.get(name) is not link:
                return
            self.problems[name] = self._clean(link, link.explain(e) if isinstance(e, ModelError) else str(e))
            log.warning("%s: no list of models: %s", link.name, self._clean(link, str(e)))
        self.on_change()

    def refresh(self, most=0):
        """Look for new models in the background. most: only for lists that are older than this many seconds, and for missing ones."""
        for name, link in self.all.items():
            if link.connected() and time.monotonic() - self.busy.get(name, -1e9) > (most if name in self.lists else 20):
                self.busy[name] = time.monotonic()
                threading.Thread(target=self.look, args=(name,), daemon=True).start()

    def _changed(self, name, signed):
        """Something about signing in to a company's program."""
        if signed:
            self.ended.pop(name, None)
            self.look(name)
            self.settle(name)
        self.on_change()
        if signed:
            self.on_signed(name)

    def _size(self, name, model, size):
        """How much a model holds, which this connection only tells in a chat."""
        have = self.lists.get(name) or []
        if any(m["id"] == model and m.get("context") != size for m in have):
            self.keep(name, [dict(m, context=size) if m["id"] == model else m for m in have])
            self.on_change()

    def _grok_signed(self, models, problem):
        if models:
            self.keep("grok", models)
        if problem:
            self.problems["grok"] = problem
        self.settle("grok")
        self.on_change()
        self.on_signed("grok")

    def settle(self, name=None):
        """See that new chats start with a model of a connection that is there. name: the one that was just made. It's the one that
        the service itself starts with, or the first in its list."""
        have, link = self.models(), self.link(self.settings.model)
        if not have or link and link.connected():
            return
        first = next((m for m in have if m["link"] == name), have[0])
        usual = next((m["id"] for m in self.lists.get(first["link"]) or () if m.get("usual")), None)
        self.settings.save({"model": "%s:%s" % (first["link"], usual) if usual else first["id"], "replaced": ""})

    def chosen(self):
        """The models in your settings, by their names in the list of models."""
        s = self.settings
        return {"model": self.full(s.model), "agent_models": list(dict.fromkeys(self.full(m) for m in s.agent_models)), "web_model": self.full(s.web_model),
                "title_model": s.title_model if s.title_model == "none" else self.full(s.title_model), "replaced": s.replaced}

    def offered(self, model):
        """Is its connection there, and the model in its list? As long as there is no list, it counts as offered."""
        link, (name, own) = self.link(model), self.split(model)
        return bool(link and link.connected()) and (name not in self.lists or any(m["id"] == own for m in self.lists[name]))

    def _replace(self, name, gone=None, names={}):
        """Models in your settings that this connection doesn't offer any more: the newest of the same kind takes their place, if there
        is a newer one. gone: one that it has just refused. names: what they were called. Chats keep theirs."""
        have, said = {m["id"]: m.get("name") or m["id"] for m in self.lists.get(name) or ()}, []
        def now(model):
            link, own = self.split(model)
            new = link == name and (own not in have or own == gone) and newest(own, have)
            if not new:
                return model
            text = "%s isn't offered any more. %s took its place in Settings." % (have.get(own) or names.get(own) or own, have[new])
            if text not in said:
                said.append(text)
            return "%s:%s" % (name, new)
        with self.lock:
            s = self.settings
            changes = {key: now(getattr(s, key)) for key in ("model", "title_model", "web_model")}
            changes["agent_models"] = list(dict.fromkeys(now(m) for m in s.agent_models))
            if said:
                s.save(dict(changes, replaced=" ".join(said)))
        return bool(said)

    # ---------------------------------------------------------------- what the page shows

    def shown(self):
        out = []
        for name, link in self.all.items():
            one = {"id": name, "name": link.name, "connected": link.connected(), "account": link.account(), "problem": self.ended.get(name) or self.problems.get(name, ""), "over": name in self.ended, "models": len(self.lists.get(name, ()))}
            if name == "chatgpt" and not link.connected():
                one["before"] = link.have.get("email", "")
            if getattr(link, "keeps", False):
                one["cache"] = link.cache
            limit = self.limit(link)
            if limit:
                one["limit"] = limit
            if getattr(link, "service", None):
                one.update(other=link.kind, key=bool(link.key), context=link.service.get("context"))
            if hasattr(link, "shown"):
                one["signing"] = link.shown()
            out.append(one)
        return out

    def tidy(self, there):
        for link in list(self.all.values()):
            if hasattr(link, "tidy"):
                try:
                    link.tidy(there)
                except Exception as e:  # it's done with the next chat that is deleted, or at the next start
                    log.warning("what %s keeps of deleted chats: %s", link.name, e)

    def close(self):
        for link in self.all.values():
            if hasattr(link, "close"):
                link.close()
