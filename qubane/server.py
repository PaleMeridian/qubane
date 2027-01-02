"""The web page's server. It listens on this PC only, and every request needs the key.

A website you visit could also send requests to localhost. So the key travels in a header, never in a
cookie; requests that name another host or come from another site are refused; and the page may load
nothing from elsewhere."""

import base64
import binascii
import contextlib
import hmac
import html
import http.server
import ipaddress
import json
import logging
import os
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
import types
import urllib.parse

from . import VERSION, desktop, places, windows
from . import tools as T
from .engine import Engine
from .links import KINDS as SERVICES
from .links import Links, called_after
from .llm import ModelError, too_large
from .preview import Apps, Previews
from .sandbox import BITS32, NeedsConfirmation, SandboxError, automatic, gpu_here, machine
from .settings import CACHES, DEFAULTS, DISKS, PERIODS, SECRET
from .skills import Changed, Exists, from_page
from .terminal import Terminals

log = logging.getLogger("qubane")
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
VENDOR = os.path.join(WEB, "vendor")
KINDS = {".mjs": "text/javascript; charset=utf-8", ".woff2": "font/woff2", ".pfb": "application/octet-stream", ".bcmap": "application/octet-stream", ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png"}
SAFETY = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; connect-src 'self'; "
                               "font-src 'self' data:; worker-src 'self'; frame-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin", "Cache-Control": "no-store"}
MOST = 60 * 1048576
ON_PAGE = ("anthropic_url", "anthropic_key", "openai_url", "openai_key", "exa_key", "model", "effort", "agent_models", "agent_effort", "tools_off", "instructions", "theme", "messages", "reasoning", "tool_calls", "group_steps", "gpu", "late_tasks", "late_seconds", "agents_at_once", "memory_gb", "cpus", "web_answers", "title_model", "web_model", "replaced", "summarize_at_percent", "notify",
           "context_tokens", "idle_stop_minutes", "expire_days", "command_timeout", *DISKS)


NAMES = {"agents_at_once": "The number of subagents", "memory_gb": "The memory for a chat", "cpus": "The number of cores for a chat", "late_seconds": "How late a task may run", "summarize_at_percent": "How full a chat may get", "context_tokens": "The context size", "idle_stop_minutes": "The time until unused containers stop",
         "expire_days": "The time until unused workspaces are deleted", "command_timeout": "The time a command may take",
         "workspace_mb": "The size of the workspace", "temp_mb": "The size of the temp folder", "changes_mb": "The size for changes to review", "archive_mb": "The size of the archive"}


def whole(value):
    """Texts without half characters, such as a cut-off emoji. They can't be saved or sent."""
    if isinstance(value, str):
        return re.sub("[\ud800-\udfff]", "\ufffd", value)
    return [whole(v) for v in value] if isinstance(value, list) else {whole(k): whole(v) for k, v in value.items()} if isinstance(value, dict) else value


class Raw(bytes):
    """An answer that isn't JSON."""


class Refused(Exception):
    def __init__(self, status, message, **more):
        super().__init__(message)
        self.status, self.more = status, more


def web_key(data):
    path = os.path.join(data, "web-key")
    try:
        with open(path, encoding="utf-8") as f:
            key = f.read().strip()
        if len(key) >= 32:
            return key
    except FileNotFoundError:
        pass
    key = secrets.token_urlsafe(32)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        f.write(key)
    return key


def themes(data):
    """The built-in themes and your own: files in ~/qubane/themes. The first line can give a name: /* My theme */"""
    found = {}
    for folder, own in ((os.path.join(WEB, "themes"), False), (os.path.join(data, "themes"), True)):
        for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else ():
            match = re.fullmatch(r"([A-Za-z0-9_-]{1,40})\.css", name)
            if match:
                with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as f:
                    title = re.match(r"\s*/\*\s*([^*\n]{1,40}?)\s*\*/", f.readline())
                key = ("own-" if own else "") + match.group(1)
                found[key] = {"id": key, "name": title.group(1) if title else match.group(1), "own": own, "path": os.path.join(folder, name)}
    return found


def changed_models(now, change):
    """The models for subagents after one was added, removed or made the first. At least one stays."""
    now = list(dict.fromkeys(now))
    if isinstance(change.get("add"), str):
        now += [change["add"]] * (change["add"] not in now)
    if "remove" in change:
        now = [m for m in now if m != change["remove"]] or now
    if change.get("first") in now:
        now = [change["first"]] + [m for m in now if m != change["first"]]
    return now


class App:
    def __init__(self, box):
        self.box, self.settings = box, box.settings
        self.links = Links(self.settings, box)
        self.engine = Engine(box, self.links)
        self.key = web_key(self.settings.data)
        self.port = self.settings.web_port
        self.previews = Previews(box, os.path.join(VENDOR, "diagrams"), os.path.join(VENDOR, "word"))
        self.apps = self.engine.apps = Apps(box, self.port)
        self.terminals = self.engine.terminals = Terminals(box)
        self.desktop = self.engine.desktop = desktop.Desktop(self.engine, "http://localhost:%d/#key=%s" % (self.port, self.key))
        self.frames = "frame-src 'self' " + " ".join("http://*.localhost:%d" % port for port in self.apps.ports())
        self.links.refresh()
        if box.images:
            box.images.on_change = self.engine.images_changed

    # Every method below answers one address: (method, pattern) in ROUTES. "body" is the JSON that was sent.

    def values(self):
        """The settings as the page has them."""
        s = self.settings
        values = {k: getattr(s, k) for k in ON_PAGE if k not in SECRET}
        values.update({k + "_set": bool(getattr(s, k)) for k in SECRET})
        values.update(self.links.chosen())
        return values

    def tell_settings(self):
        """Every open window learns of them."""
        with self.engine.bus.lock:
            self.engine.bus.send({"type": "settings", "chat": None, "settings": self.values()})

    def state(self, body):
        s = self.settings
        self.links.refresh(6 * 3600)
        return dict(self.engine.chats(), now=time.time(), settings=self.values(), tools=[{"name": n, "label": label, "about": about.split(". ")[0] + "."} for n, label, about, _ in T.SPECS if n != "background"],
                    themes=[{k: t[k] for k in ("id", "name", "own")} for t in themes(s.data).values()], models=self.links.models(), links=self.links.shown(), version=VERSION, getting=self.box.images.shown() if self.box.images else [], data=s.data, gpu_here=gpu_here(), bits32_here=BITS32, machine={"memory_gb": round(machine()[0] / 1024, 1), "cpus": machine()[1], "windows": windows.here(), "automatic": automatic()}, drawing="/preview/%s/draw.html" % self.previews.drawing, word="/preview/%s/word.html" % self.previews.word, themes_at=os.path.join(WEB, "themes"), desktop=self.desktop.shown())

    def get_again(self, body, which):
        self.box.images.begin(which)
        return {}

    def change_settings(self, body):
        body = {k: v for k, v in body.items() if k in ON_PAGE and not k.startswith(("anthropic_", "openai_"))}
        if body.get("exa_key"):
            body["exa_key"] = str(body["exa_key"]).strip()
            if re.search(r"[^\x21-\x7e]", body["exa_key"] or " "):
                raise Refused(400, "That isn't a key. It has characters that keys don't have.")
        off, models = body.get("tools_off"), body.get("agent_models")
        if isinstance(off, list):
            body["tools_off"] = [n for n in off if n in T.NAMES]
        elif isinstance(off, dict):  # only what is different, so that no window undoes what another one changed: {name: is it off}
            body["tools_off"] = lambda now: [n for n in now if off.get(n) is not False] + [n for n in T.NAMES if off.get(n) is True and n not in now]
        if isinstance(models, dict):  # the same: {"add", "remove" or "first": a model}
            body["agent_models"] = lambda now: changed_models([m and self.links.full(m) for m in now], models)
        try:
            with self.engine.new_defaults():
                self.settings.save(body)
        except ValueError as e:
            text = re.sub(r"^(\w+) in .*?settings\.json", lambda m: NAMES.get(m.group(1), m.group(1)), str(e))
            raise Refused(400, text)
        if "agents_at_once" in body:
            for run in list(self.engine.runs.values()):
                run.team.fill()
        self.tell_settings()
        return self.state({})

    def starts(self, body):
        """Does Qubane start with the PC?"""
        return {"on": desktop.autostart()}

    def set_start(self, body):
        return {"on": desktop.autostart(body.get("on") is True)}

    def seen(self, body):
        """A window of the page came into view, or left it."""
        self.desktop.look(str(body.get("window")), body.get("seen") is True)
        return {}

    def plan(self, body):
        return {"plans": self.links.usage(), "now": time.time()}

    # -- connections to models

    def connect(self, body, name):
        """The company's own API."""
        cache, limit = self.cache(body, name, getattr(self.settings, "cache_" + name)), self.limit(body, name)
        url, key, models = self.tried(body, name, getattr(self.settings, name + "_url"), getattr(self.settings, name + "_key"), saved=name)
        self.settings.save({name + "_url": url, name + "_key": key, "cache_" + name: cache, **limit})
        return self.connected(name, models)

    @staticmethod
    def limit(body, name):
        """The spending limit: an amount in dollars, or None for none, and for how long it is."""
        if "limit" not in body:
            return {}
        most, every = body["limit"], body.get("every") or "day"
        if most is not None and (isinstance(most, bool) or not isinstance(most, (int, float)) or not 0.01 <= most <= 1e6):
            raise Refused(400, "The spending limit must be an amount in dollars, such as 10. Leave it empty for none.")
        if every not in PERIODS:
            raise Refused(400, "The spending limit must be for a day, a week or a month.")
        return {"limit_" + name: round(most or 0, 2), "period_" + name: every}

    def cache(self, body, kind, before=None):
        """How long it keeps a chat cached: what was chosen, or else what it was."""
        chosen = body.get("cache") or (before if before in CACHES[kind] else CACHES[kind][0])
        if chosen not in CACHES[kind]:
            raise Refused(400, "The cache time must be one of: %s." % ", ".join(CACHES[kind]))
        return chosen

    def set_service(self, body, sid=None):
        """Another one that works the same way."""
        kind, name = body.get("kind"), " ".join(str(body.get("name") or "").split())[:60]
        before = self.links.all[sid].service if sid and sid in self.links.all else None
        if sid and not before:
            raise Refused(404, "That service isn't there any more.")
        if kind not in SERVICES:
            raise Refused(400, "kind must be anthropic or openai.")
        if not str(body.get("url") or "").strip():
            raise Refused(400, "The address is missing.")
        cache, context = self.cache(body, kind, before and before.get("cache")), body.get("context") or None
        if context is not None and (type(context) is not int or not 1000 <= context <= 10000000):
            raise Refused(400, "The context size must be a number of tokens, such as 32000.")
        url, key, models = self.tried(body, kind, before and before["url"], before and before["key"], name, other=True, saved=sid if before and before["kind"] == kind else "")
        return self.connected(self.links.set_service(kind, name, url, key, sid, cache, context), models)

    def connected(self, name, models):
        if models is not None:
            self.links.keep(name, models)
        self.links.settle(name)
        self.engine.links_changed()
        if models is not None:  # else nothing was tried
            self.links.on_signed(name)
        self.tell_settings()
        return self.state({})

    def tried(self, body, name, old_url, old_key, called="", other=False, saved=""):
        """Try an address and a key. Returns (address, key, models) when they work. old_url, old_key: what is saved.
        When it's still that, nothing is tried and models is None, so the rest can be changed while the service is down."""
        kind, usual = SERVICES[name], DEFAULTS[name + "_url"]
        url, key = str(body.get("url") or "").strip() or usual, str(body.get("key") or "").strip()
        if "://" not in url:
            url = ("http://" if is_near(url) else "https://") + url
        url = re.sub(r"(/v\d\w*|/openai)/models/*$", r"\1", re.sub("(/chat)?/completions/*$|/(responses|messages)/*$", "", url))  # the whole address of a request, as many services show it
        try:
            self.settings.check(name + "_url", url)
        except ValueError:
            raise Refused(400, "That isn't an address. It looks like %s." % usual)
        url = usual if re.sub("^http:", "https:", url).rstrip("/").removesuffix("/v1") == re.sub("^http:", "https:", usual).removesuffix("/v1") else url
        left = not key and old_key and url != old_url  # a saved key never goes to another address
        if not key and not left:
            key = old_key or ""
        if other and url == usual:
            raise Refused(400, "That is the address of the %s itself. Add the key there." % kind.name)
        if not key and url == usual:
            raise Refused(400, "The key is missing.")
        if (url, key) == (old_url, old_key) and saved in self.links.lists and saved not in self.links.problems:
            return url, key, None
        if re.search(r"[^\x21-\x7e]", key):
            raise Refused(400, "That isn't a key. It has characters that keys don't have.")
        there = types.SimpleNamespace(data=self.settings.data), {"id": name, "name": called or (called_after(url) if url != usual else kind.name), "url": url, "key": key}
        link = kind(*there)
        try:
            models = link.check()
            if not models:
                raise ModelError("empty", "It works, but it has no models that Qubane can use.")
        except ModelError as e:
            if e.kind == "other_kind" and other:
                works = {"anthropic": "openai", "openai": "anthropic"}[name]
                if SERVICES[works](*there).answers(otherwise=False):
                    raise Refused(502, "This service works like %s. Choose that under \"Works like\"." % {"anthropic": "Anthropic", "openai": "OpenAI"}[works])
            if e.kind == "authentication_error" and not key:
                raise Refused(502, "%s wants a key.%s" % (link.name, " The saved one was for another address, so it wasn't sent there." if left else ""))
            raise Refused(502, self.links._clean(link, link.explain(e)).replace(" Check it in Settings, under Connections.", "").replace(" Check it in Settings.", ""))
        return url, key, models

    def disconnect(self, body, name):
        said = ""
        if name in ("anthropic", "openai"):
            self.settings.save({name + "_url": DEFAULTS[name + "_url"], name + "_key": ""})
        elif name not in self.links.all:
            raise Refused(404, "That service isn't there any more.")
        elif getattr(self.links.all[name], "service", None):
            self.links.remove_service(name)
        elif name == "chatgpt" and not self.links.all[name].sign_out():
            said = "Signed out here, but OpenAI didn't confirm it. To be sure, disconnect Qubane in ChatGPT's settings."
        elif name in ("claude", "antigravity") and not self.links.all[name].sign_out():
            said = "Signed out here, but %s didn't confirm it." % self.links.all[name].name
        elif name == "grok" and not self.links.all[name].sign_out():
            said = "Signed out here, but xAI didn't confirm it. To be sure, remove the access in your xAI account."
        self.links.forget(name)
        self.links.settle()
        self.engine.links_changed()
        self.tell_settings()
        return dict(self.state({}), said=said)

    def sign_in_to(self, body, name):
        """Returns the address of the sign-in page, or None when it comes later."""
        if name in ("claude", "grok", "antigravity"):
            url = self.links.all[name].sign_in()
            self.engine.links_changed()
            return {"url": url}
        return {"url": self.links.all["chatgpt"].sign_in("http://127.0.0.1:%d/auth/callback" % self.port, other=body.get("other") is True)}

    def sign_in_code(self, body):
        self.links.all["claude"].code(str(body.get("code") or ""))
        return {}

    def cancel_sign_in(self, body, name):
        self.links.all[name].cancel()
        self.engine.links_changed()
        return {}

    def came_back(self, query):
        """From ChatGPT's sign-in page."""
        try:
            name = self.links.all["chatgpt"].signed_in(query)
        except ValueError:  # it can know by now who you are, and then the page offers another account
            self.engine.links_changed()
            raise
        self.links.look("chatgpt")
        self.links.settle("chatgpt")
        self.engine.links_changed()
        self.links.on_signed("chatgpt")
        return name

    def new_chat(self, body):
        return {"id": self.engine.create(reuse=True, have=str(body.get("have") or ""))}

    def get_chat(self, body, cid):
        return self.engine.snapshot(cid)

    def edit_chat(self, body, cid):
        if "tools_off" in body and not isinstance(body["tools_off"], list):
            raise Refused(400, "tools_off must be a list.")
        self.engine.edit(cid, **{k: v for k, v in body.items() if k in ("title", "model", "effort", "tools_off", "persistent", "gpu", "memory_gb", "cpus", "workspace_gb", "bits32", "offline", "pinned", "place")})
        return {}

    def make_place(self, body):
        return {"id": self.engine.set_place(body.get("name"))}

    def rename_place(self, body, pid):
        return {"id": self.engine.set_place(body.get("name"), pid)}

    def delete_place(self, body, pid):
        self.engine.delete_place(pid)
        return {}

    # -- MCP servers

    def add_server(self, body):
        with self.engine.new_defaults():
            return {"id": self.engine.servers.save(body)}

    def paste_servers(self, body):
        with self.engine.new_defaults():
            return {"ids": self.engine.servers.paste(str(body.get("text") or ""))}

    def edit_server(self, body, sid):
        with self.engine.new_defaults():
            return {"id": self.engine.servers.save(body, sid)}

    def delete_server(self, body, sid):
        self.engine.servers.delete(sid)
        return {}

    def look_server(self, body, sid):
        self.engine.servers.shut(sid)
        self.engine.servers.look(sid)
        return {}

    def sign_in(self, body, sid):
        return {"url": self.engine.servers.sign_in(sid)}

    def sign_out(self, body, sid):
        self.engine.servers.sign_out(sid)
        return {}

    def use_server(self, body, cid, sid):
        self.engine.servers.use(cid, sid, body.get("on") is True)
        self.engine.changed(cid)
        return {}

    def permit(self, body, cid, n):
        self.engine.run(cid).permit(int(n), body.get("how"), body.get("message") or "")
        return {}

    # -- skills, memory and scheduled tasks

    def add_skills(self, body):
        """Files from the page: a zip, a SKILL.md or a whole folder. Or one that was written there."""
        skills = self.box.skills
        if "files" in body:
            if not isinstance(body["files"], list) or not body["files"]:
                raise Refused(400, "There are no files in it.")
            names = skills.add(from_page(body["files"]), body.get("replace") is True)
        else:
            names = [skills.save(str(body.get("name") or ""), str(body.get("about") or ""), str(body.get("text") or ""))]
        self.engine.skills_changed()
        return {"names": names}

    def get_skills(self, body):
        """As they are in their folder now, where you can change them too."""
        return {"skills": self.engine.skills_shown()}

    def get_skill(self, body, name):
        skill = self.box.skills.get(name)
        if not skill:
            raise Refused(400, "That skill isn't there any more.")
        return dict(skill, files=self.box.skills.files(name), version=self.box.skills.version(name))

    def edit_skill(self, body, name):
        skills = self.box.skills
        if "text" in body:
            try:
                name = skills.save(str(body.get("name") or name), str(body.get("about") or ""), str(body["text"]), before=name, seen=body.get("seen"))
            except Changed as e:
                raise Refused(412, str(e))  # the page asks, and sends it again without seen
        if "auto" in body:
            skills.set_auto(name, body["auto"])
        self.engine.skills_changed()
        return {"name": name}

    def delete_skill(self, body, name):
        self.box.skills.delete(name)
        self.engine.skills_changed()
        return {}

    def open_skills(self, body):
        os.makedirs(self.box.skills.at, exist_ok=True)
        self.engine.skills_changed()
        opened, shown = open_in_windows(self.box.skills.at)
        return {"path": shown, "opened": opened}

    def add_proposed(self, body, cid, n):
        return {"names": self.engine.add_proposed(cid, int(n), body.get("replace") is True)}

    def add_bucket(self, body):
        bid = self.engine.buckets.make(body.get("name"), body.get("about"), body.get("most", 8000))
        self.engine.memory_changed()
        return {"id": bid}

    def get_bucket(self, body, bid):
        return dict(self.engine.buckets.get(bid), earlier=self.box.store.bucket_texts(bid))

    def edit_bucket(self, body, bid):
        had = self.engine.buckets.get(bid)["chats"]
        self.engine.buckets.edit(bid, body.get("version"), **{k: v for k, v in body.items() if k in ("name", "about", "most", "text", "everywhere")})
        self.engine.memory_changed(*had)
        return dict(self.engine.buckets.get(bid))

    def delete_bucket(self, body, bid):
        had = self.engine.buckets.get(bid)["chats"]
        self.engine.buckets.delete(bid)
        self.engine.memory_changed(*had)
        return {}

    def restore_bucket(self, body, bid, n):
        self.engine.buckets.restore(bid, int(n))
        self.engine.memory_changed()
        return self.get_bucket({}, bid)

    def connect_bucket(self, body, cid, bid):
        self.engine.connect_memory(cid, bid, body.get("on") is True)
        return {}

    def add_task(self, body):
        return {"id": self.engine.schedule.make(str(body.get("chat") or ""), body, "you")["id"]}

    def edit_task(self, body, tid):
        self.engine.schedule.edit(tid, body)
        return {}

    def delete_task(self, body, tid):
        self.engine.schedule.delete(tid)
        return {}

    def run_task(self, body, tid):
        self.engine.schedule.run_now(tid)
        return {}

    def clear_tasks(self, body):
        self.engine.schedule.clear()
        return {}

    def save_file(self, body, cid):
        """What you changed in the panel. Refused when the file isn't what you had any more."""
        try:
            data = base64.b64decode(body["data"], validate=True)
            path, before = str(body["path"]), str(body["before"])
        except (KeyError, TypeError, binascii.Error):
            raise Refused(400, "The file didn't arrive completely.")
        now = self.engine.write_file(cid, path, data, before)
        return {"saved": now} if now else {"changed": True}

    def search(self, body):
        text = str(body.get("text") or "").strip()
        return {"found": self.box.store.search(text) if text else {}}

    def prompt(self, body, cid):
        return self.engine.prompt(cid)

    def files(self, body, cid):
        return self.box.list_files(cid, body.get("archive") is True, str(body.get("path") or ""))

    def terminal(self, body, cid):
        """What you type in the terminal, and its size."""
        t = self.terminals.get(cid)
        t.left = time.monotonic()  # a page that is hidden says like this that it still wants it
        if isinstance(body.get("size"), list) and len(body["size"]) == 2 and all(isinstance(n, int) for n in body["size"]):
            t.resize(*body["size"])
        if isinstance(body.get("input"), str):
            t.write(body["input"].encode("utf-8", "replace"))
        return {}

    def close_terminal(self, body, cid):
        self.terminals.close(cid)
        return {}

    def delete_chat(self, body, cid):
        return {"kept": self.engine.delete(cid, keep_archive=body.get("keep_archive", True) is not False)}

    def send(self, body, cid):
        images, files = [], []
        run, edit = self.engine.run(cid), body.get("edit")
        if edit is not None:  # this takes the place of an earlier message, and everything after that one goes
            old = next((i for i in self.box.store.items(cid) if i["id"] == edit and i["kind"] == "user"), None)
            if not old:
                raise Refused(400, "That message isn't there any more.")
            files += [f for f in old["data"].get("files") or [] if f in (body.get("kept") or [])]
        for f in body.get("files") or []:
            try:
                data = base64.b64decode(f["data"], validate=True)
                name = re.sub(r"[^\w .()\[\],+&'!-]", "_", str(f["name"])).strip(" .") or "file"
                while len(name.encode()) > 200:  # the end stays, because it says what kind of file it is
                    name = name[1:]
            except (KeyError, TypeError, binascii.Error):
                raise Refused(400, "A file didn't arrive completely.")
            kind = T.image_kind(data)
            if kind and len(data) <= 5 * 1048576 and not too_large(data):
                images.append({"type": kind, "data": f["data"], "name": name})
            else:
                path = self.box.write_new(cid, "/workspace/uploads", name, data)
                files.append(path)
        text = str(body.get("text") or "")
        if edit is not None:
            if not text.strip() and not images and not files:
                raise Refused(400, "The message is empty.")
            run.stop(wait=20)
            run.rewind(edit)
        run.send(text, images, files, now=body.get("now") is True)
        return {}

    def rewind(self, body, cid, n):
        run = self.engine.run(cid)
        run.stop(wait=20)
        return run.rewind(int(n))

    def act(self, body, cid, what):
        run = self.engine.run(cid)
        if what == "stop":
            run.stop()
        elif what == "stop-agents":
            run.team.halt_all()
        elif what == "halt" and run.parent:  # one that may not have started yet
            team = self.engine.run(run.parent).team
            if cid in team.members:
                team.halt(team.members[cid])
        elif what.startswith("work/"):  # something in the background, from the list on the page
            run.team.halt_one(what[5:])
        elif what == "now":
            run.send_now()
        elif what == "retry":
            run.retry()
        elif what == "summarize":
            run.summarize()
        elif what == "stop-container":
            run.stop(wait=20)
            run.team.halt_all()
            for m in list(run.team.members.values()) + run.team.jobs.active():
                m.over.wait(20)
            self.apps.close(cid)
            self.terminals.close(cid)
            self.box.stop(cid)
        return {}

    def revise(self, body, cid, n):
        self.engine.run(cid).revise(int(n), body.get("held") is True, str(body["text"]) if body.get("text") is not None else None)
        return {}

    def unsend(self, body, cid, n):
        return self.engine.run(cid).unsend(int(n))

    def answer(self, body, cid, n):
        if "choice" in body or "text" in body:
            self.engine.run(cid).choose(int(n), body.get("choice"), str(body.get("text") or ""))
            return {}
        self.engine.run(cid).answer(int(n), body.get("approve") is True, body.get("path"), body.get("level", "read"), body.get("confirmed") is True, body.get("message") or "", body.get("seen"))
        return {}

    def folders(self, body):
        """For choosing a folder: those shared before, and where to begin looking for another."""
        return {"recent": self.box.recent_folders(), "places": places.begin()}

    def browse(self, body):
        return self.box.browse(str(body.get("path") or ""))

    def forget_folder(self, body):
        self.box.store.forget_folder(str(body.get("path") or ""))
        return {}

    def look(self, body, cid):
        return self.box.look_at_folder(str(body.get("path") or ""), body.get("level", "read"))

    def add_folder(self, body, cid):
        return self.engine.add_folder(cid, str(body.get("path") or ""), body.get("level", "read"), body.get("name") or None, body.get("confirmed") is True, body.get("seen"))

    def change_folder(self, body, cid, name):
        return self.engine.set_level(cid, name, body.get("level"), body.get("confirmed") is True)

    def remove_folder(self, body, cid, name):
        return self.engine.remove_folder(cid, name, body.get("confirmed") is True)

    def review(self, body, cid, name):
        return self.box.review(cid, name)

    def difference(self, body, cid, name, token, n):
        return self.box.review_difference(cid, name, token, int(n))

    def review_picture(self, body, cid, name, token, n, which):
        return Raw(self.box.review_picture(cid, name, token, int(n), which))

    def finish_review(self, body, cid, name, token):
        ids = body.get("ids")
        if not isinstance(ids, list) or not all(isinstance(n, int) and not isinstance(n, bool) and n >= 0 for n in ids):
            raise Refused(400, "ids must be a list of numbers.")
        return {"results": self.engine.finish_review(cid, name, token, sorted(set(ids)), body.get("apply") is True)}

    def usage(self, body, cid):
        self.box.chat(cid)
        self.engine.check_folders(cid)
        memory, cpus = self.box.limits(cid)
        return dict(self.box.usage(cid), container=self.box._status(cid), limits={"memory_gb": round(memory / 1024, 1), "cpus": cpus, "used_mb": self.box.in_use(cid) if self.box._status(cid) == "running" else None}, fill=self.box.store.fill(cid))

    def file(self, body, cid):
        """A file from the chat, for the preview panel."""
        if body.get("awake") and self.box._status(cid) != "running":  # only to look whether it's still the same
            raise Refused(409, "The container isn't running.")
        return Raw(self.engine.read_file(cid, str(body.get("path") or "")))

    def preview(self, body, cid):
        self.box.chat(cid)
        text = body.get("text")
        if text is None and not isinstance(body.get("path"), str) or text is not None and not isinstance(text, str):
            raise Refused(400, "There is nothing to show.")
        return {"url": self.previews.page(cid, body.get("path"), text, body.get("libraries") is True and not self.box.offline(cid))}

    def browser(self, body, cid, what):
        if what == "start":
            self.engine.open_browser(cid)
            return {}
        if what in ("take", "release"):
            self.engine.browser_control(cid, what == "take")
            return {}
        if what == "close":
            self.engine.browsers.close(cid)
            return {}
        b = self.engine.browsers.get(cid)
        if not b:
            raise Refused(400, "The browser isn't running any more.")
        if what == "size":  # also while the model has control: it's only about your window
            size = [body.get("width"), body.get("height")]
            if not all(isinstance(n, int) and not isinstance(n, bool) and 0 < n < 20000 for n in size):
                raise Refused(400, "The size must be two numbers.")
            b.fit(tuple(size), fixed=False if body.get("fill") is True else None)
            return {}
        if what == "do":
            events = body.get("events")
            if not isinstance(events, list) or not all(isinstance(e, dict) and "t" in e for e in events):
                raise Refused(400, "events must be a list.")
            try:
                return b.do(events[:500])
            except (KeyError, TypeError):
                raise Refused(400, "One of the events isn't complete.")
        tab = b.active
        if not b.human or not tab.chooser:
            raise Refused(400, "The page doesn't ask for a file any more.")
        names = []
        for f in body.get("files") or []:
            try:
                names.append(b.bring(str(f["name"]), base64.b64decode(f["data"], validate=True)))
            except (KeyError, TypeError, binascii.Error):
                raise Refused(400, "A file didn't arrive completely.")
        b.files(tab, names)
        return {}

    def open_app(self, body, cid):
        port = body.get("port")
        if not isinstance(port, int) or isinstance(port, bool) or not 0 < port < 65536:
            raise Refused(400, "That isn't a port.")
        self.box.chat(cid)
        return {"url": self.apps.open(cid, port)}

    def close_app(self, body, cid, port):
        self.apps.close(cid, int(port))
        return {}

    def open_files(self, body, cid):
        where = self.box.open_folder(cid, archive=body.get("archive") is True)
        opened, shown = open_in_windows(where)
        return {"path": shown, "opened": opened}


def is_near(address):
    """Is this address on your PC or your own network? Only there can a key travel without encryption."""
    host = urllib.parse.urlsplit("//" + address).hostname or ""
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return "." not in host or host.endswith((".local", ".lan", ".home", ".internal", ".localhost"))


def open_in_windows(where, page=False):
    """Open a folder in Explorer, or an address in the browser. Returns whether that worked, and what Windows calls it.
    Explorer shows the Documents folder for an address with a = in it, so addresses go another way."""
    shown = where
    if not page:
        with contextlib.suppress(OSError):
            shown = subprocess.run(["wslpath", "-w", where], capture_output=True, text=True).stdout.strip() or where
    for program in ("rundll32.exe", "/mnt/c/Windows/System32/rundll32.exe") if page else ("explorer.exe", "/mnt/c/Windows/explorer.exe"):
        with contextlib.suppress(OSError):  # not there, or this WSL can't start Windows programs
            subprocess.Popen([program] + (["url.dll,FileProtocolHandler"] if page else []) + [shown],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return True, shown
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):  # Linux without Windows around it
        with contextlib.suppress(OSError):
            subprocess.Popen(["xdg-open", where], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return True, shown
    return False, shown


SKILL, HEX = r"([a-z0-9][a-z0-9-]{0,63})", r"([0-9a-f]{6,8})"
CID, NAME = r"([a-z0-9]{6,32})", r"([A-Za-z0-9][A-Za-z0-9._-]{0,63})"
ROUTES = [(m, re.compile(p + r"\Z"), f) for m, p, f in (
    ("GET", "/api/state", App.state), ("GET", "/api/usage", App.plan), ("GET", "/api/autostart", App.starts), ("POST", "/api/autostart", App.set_start), ("POST", "/api/seen", App.seen), ("POST", "/api/getting/(base|browser)", App.get_again), ("PATCH", "/api/settings", App.change_settings), ("POST", "/api/links/(anthropic|openai)", App.connect), ("DELETE", "/api/links/(claude|chatgpt|grok|antigravity|anthropic|openai|other-[0-9a-f]{6})", App.disconnect), ("POST", "/api/services", App.set_service), ("POST", "/api/services/(other-[0-9a-f]{6})", App.set_service),
    ("POST", "/api/links/(claude|chatgpt|grok|antigravity)/sign-in", App.sign_in_to), ("POST", "/api/links/claude/code", App.sign_in_code), ("DELETE", "/api/links/(claude|grok|antigravity)/sign-in", App.cancel_sign_in),
    ("POST", "/api/places", App.make_place), ("PATCH", "/api/places/([0-9a-f]{8})", App.rename_place), ("DELETE", "/api/places/([0-9a-f]{8})", App.delete_place),
    ("GET", "/api/skills", App.get_skills), ("POST", "/api/skills", App.add_skills), ("POST", "/api/skills/open", App.open_skills), ("GET", "/api/skills/" + SKILL, App.get_skill), ("PATCH", "/api/skills/" + SKILL, App.edit_skill),
    ("DELETE", "/api/skills/" + SKILL, App.delete_skill), ("POST", r"/api/chats/%s/proposed/(\d+)" % CID, App.add_proposed),
    ("POST", "/api/servers", App.add_server), ("POST", "/api/servers/paste", App.paste_servers), ("PATCH", "/api/servers/" + HEX, App.edit_server), ("DELETE", "/api/servers/" + HEX, App.delete_server),
    ("POST", "/api/servers/%s/look" % HEX, App.look_server), ("POST", "/api/servers/%s/sign-in" % HEX, App.sign_in), ("POST", "/api/servers/%s/sign-out" % HEX, App.sign_out),
    ("POST", "/api/chats/%s/servers/%s" % (CID, HEX), App.use_server), ("POST", r"/api/chats/%s/permit/(\d+)" % CID, App.permit),
    ("POST", "/api/memory", App.add_bucket), ("GET", "/api/memory/" + HEX, App.get_bucket), ("PATCH", "/api/memory/" + HEX, App.edit_bucket), ("DELETE", "/api/memory/" + HEX, App.delete_bucket),
    ("POST", r"/api/memory/%s/restore/(\d+)" % HEX, App.restore_bucket), ("POST", "/api/chats/%s/memory/%s" % (CID, HEX), App.connect_bucket),
    ("POST", "/api/tasks", App.add_task), ("DELETE", "/api/tasks", App.clear_tasks), ("PATCH", "/api/tasks/" + HEX, App.edit_task), ("DELETE", "/api/tasks/" + HEX, App.delete_task), ("POST", "/api/tasks/%s/run" % HEX, App.run_task),
    ("POST", "/api/chats/%s/save" % CID, App.save_file), ("POST", "/api/search", App.search), ("GET", "/api/chats/%s/prompt" % CID, App.prompt), ("POST", "/api/chats/%s/list" % CID, App.files),
    ("POST", "/api/chats/%s/terminal" % CID, App.terminal), ("DELETE", "/api/chats/%s/terminal" % CID, App.close_terminal),
    ("POST", "/api/chats", App.new_chat), ("GET", "/api/chats/" + CID, App.get_chat), ("PATCH", "/api/chats/" + CID, App.edit_chat),
    ("DELETE", "/api/chats/" + CID, App.delete_chat), ("POST", "/api/chats/%s/send" % CID, App.send),
    ("POST", "/api/chats/%s/(stop|now|retry|summarize|halt|stop-agents|work/[0-9a-z]+|stop-container)" % CID, App.act), ("DELETE", r"/api/chats/%s/waiting/(\d+)" % CID, App.unsend), ("POST", r"/api/chats/%s/waiting/(\d+)" % CID, App.revise),
    ("POST", r"/api/chats/%s/rewind/(\d+)" % CID, App.rewind),
    ("GET", "/api/folders", App.folders), ("POST", "/api/folders/browse", App.browse), ("POST", "/api/folders/forget", App.forget_folder),
    ("POST", r"/api/chats/%s/answer/(\d+)" % CID, App.answer), ("POST", "/api/chats/%s/look" % CID, App.look),
    ("POST", "/api/chats/%s/folders" % CID, App.add_folder), ("PATCH", "/api/chats/%s/folders/%s" % (CID, NAME), App.change_folder),
    ("DELETE", "/api/chats/%s/folders/%s" % (CID, NAME), App.remove_folder), ("GET", "/api/chats/%s/usage" % CID, App.usage),
    ("POST", "/api/chats/%s/folders/%s/review" % (CID, NAME), App.review), ("GET", r"/api/chats/%s/folders/%s/review/([0-9a-f]{16})/(\d+)" % (CID, NAME), App.difference),
    ("GET", r"/api/chats/%s/folders/%s/review/([0-9a-f]{16})/(\d+)/(old|new)" % (CID, NAME), App.review_picture),
    ("POST", "/api/chats/%s/folders/%s/review/([0-9a-f]{16})" % (CID, NAME), App.finish_review),
    ("POST", "/api/chats/%s/file" % CID, App.file), ("POST", "/api/chats/%s/preview" % CID, App.preview), ("POST", "/api/chats/%s/apps" % CID, App.open_app),
    ("POST", "/api/chats/%s/browser/(start|take|release|close|do|files|size)" % CID, App.browser),
    ("DELETE", r"/api/chats/%s/apps/(\d{1,5})" % CID, App.close_app), ("POST", "/api/chats/%s/open" % CID, App.open_files))]


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version, server_version, sys_version = "HTTP/1.1", "Qubane", ""
    timeout = 60
    app = None

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.handle_request()

    do_POST = do_PATCH = do_DELETE = do_GET

    def handle_request(self):
        self.unread = bool(self.headers.get("Content-Length", "0") != "0" or self.headers.get("Transfer-Encoding"))
        try:
            path = urllib.parse.urlsplit(self.path).path
            preview = re.fullmatch(r"/preview/([\w-]{20,60})/(.+)", path, re.A)
            back = {"/signed-in": self.app.engine.servers.signed_in, "/auth/callback": self.app.came_back}.get(path)
            if back and self.command == "GET":  # you come back from the sign-in page of an MCP server, or of ChatGPT
                return self.send_signed_in(back)
            self.check_origin(preview)
            if preview:
                return self.send_preview(*preview.groups())
            if not path.startswith("/api/"):
                return self.send_file(path)
            if not hmac.compare_digest(self.headers.get("X-Qubane-Key", "").encode(), self.app.key.encode()):
                raise Refused(401, "This page needs its key. Open it again with the address that Qubane printed.")
            if path == "/api/events" and self.command == "GET":
                return self.send_events(dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query)))
            live = re.fullmatch(r"/api/chats/%s/browser/live" % CID, path)
            if live and self.command == "GET":
                return self.send_live(live.group(1))
            typed = re.fullmatch(r"/api/chats/%s/terminal/(\d{1,4})x(\d{1,4})(/again)?" % CID, path)
            if typed and self.command == "GET":
                return self.send_terminal(typed.group(1), int(typed.group(2)), int(typed.group(3)), bool(typed.group(4)))
            body = self.read_body()
            for method, pattern, function in ROUTES:
                match = pattern.match(urllib.parse.unquote(path))
                if match and method == self.command:
                    return self.reply(200, function(self.app, body, *match.groups()))
            raise Refused(404, "There is nothing at this address.")
        except Refused as e:
            self.reply(e.status, dict(e.more, error=str(e)))
        except NeedsConfirmation as e:
            self.reply(409, {"error": str(e), "confirm": True, "path": e.path})
        except Exists as e:
            self.reply(409, {"error": str(e), "confirm": True})
        except (SandboxError, ValueError) as e:
            self.reply(400, {"error": str(e)})
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception as e:
            log.exception("%s %s", self.command, self.path.partition("?")[0])  # what is behind it can be a code of a sign-in
            self.reply(500, {"error": "Something went wrong inside Qubane: %s: %s" % (type(e).__name__, e)})

    def send_signed_in(self, back):
        if self.headers.get("Host", "").lower() not in ("localhost:%d" % self.app.port, "127.0.0.1:%d" % self.app.port):
            raise Refused(403, "Qubane only answers at localhost.")
        try:
            title, said, status = "You're signed in to %s" % back(urllib.parse.urlsplit(self.path).query), "You can close this tab and go back to Qubane.", 200
        except (SandboxError, ValueError, ModelError) as e:
            title, said, status = "Signing in didn't work", str(e), 400
        page = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Qubane</title><link rel="icon" href="/icon.svg">
<link rel="stylesheet" href="/themes/light.css"><link rel="stylesheet" href="/themes/dark.css" media="(prefers-color-scheme: dark)"><link rel="stylesheet" href="/style.css">
<main class="signed-in"><img src="/icon.png" alt=""><h1>%s</h1><p>%s</p></main></html>""" % (html.escape(title), html.escape(said))
        self.start(status, "text/html; charset=utf-8", len(page.encode()))
        self.wfile.write(page.encode())

    def check_origin(self, preview=False):
        host = self.headers.get("Host", "").lower()
        if host not in ("localhost:%d" % self.app.port, "127.0.0.1:%d" % self.app.port):
            raise Refused(403, "Qubane only answers at localhost.")
        if preview:  # a page in its sandbox counts as another website, so here only the address is the key
            return
        origin = self.headers.get("Origin")
        if origin is not None and origin.lower() != "http://" + host or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            raise Refused(403, "Another website can't use Qubane.")

    def read_body(self):
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            raise Refused(411, "The length is missing.")
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 <= length <= MOST:
            self.close_connection = True
            raise Refused(413, "That is too large. Files can be up to about 40 MB together.")
        raw = self.rfile.read(length)
        self.unread = False
        if not raw:
            return {}
        if self.headers.get_content_type() != "application/json":
            raise Refused(415, "The request must be JSON.")
        body = whole(json.loads(raw))
        if not isinstance(body, dict):
            raise Refused(400, "The request must be a JSON object.")
        return body

    def start(self, status, kind, length=None):
        self.send_response(status)
        for name, value in SAFETY.items():
            self.send_header(name, value.replace("frame-src 'self'", self.app.frames) if name == "Content-Security-Policy" else value)
        self.send_header("Content-Type", kind)
        if length is None or self.unread:  # what is left of the request must not be taken for the next one
            self.send_header("Connection", "close")
            self.close_connection = True
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def send_preview(self, token, path):
        if self.headers.get("Sec-Fetch-Site") == "same-origin" and self.headers.get("Sec-Fetch-Dest") != "iframe":
            raise Refused(403, "Qubane's own page can only show this in a frame.")  # never as a script of its own
        found = self.app.previews.get(token, path, self.headers.get("Host", "").lower()) if self.command == "GET" else None
        if not found:
            raise Refused(404, "There is nothing at this address.")
        data, headers = found
        self.send_response(200)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def reply(self, status, data):
        raw = data if isinstance(data, Raw) else json.dumps(data).encode()
        try:
            self.start(status, "application/octet-stream" if isinstance(data, Raw) else "application/json", len(raw))
            self.wfile.write(raw)
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def send_file(self, path):
        if self.command != "GET":
            raise Refused(405, "Only the page itself is here.")
        theme = re.fullmatch(r"/themes/([A-Za-z0-9_-]+)\.css", path)
        vendor = re.fullmatch(r"/vendor/((?:[a-z_]+/)+[A-Za-z0-9._-]+)", path)
        if vendor:
            file = os.path.join(VENDOR, vendor.group(1))
            file = file if os.path.splitext(file)[1] in KINDS else None
        elif theme:
            found = themes(self.app.settings.data).get(theme.group(1))
            file = found["path"] if found else None
        else:
            name = "index.html" if path == "/" else path[1:]
            file = os.path.join(WEB, name) if re.fullmatch(r"[a-z-]+[23]?\.(html|js|css|svg|png)", name) else None
        if not file or not os.path.isfile(file):
            raise Refused(404, "There is nothing at this address.")
        with open(file, "rb") as f:
            data = f.read()
        self.start(200, KINDS[os.path.splitext(file)[1]], len(data))
        self.wfile.write(data)

    def send_events(self, about):
        with self.app.desktop.window(about.get("window", ""), about.get("seen") == "1"), self.app.engine.bus.listen() as q:
            self.start(200, "text/event-stream")
            self.wfile.write(b'data: {"type": "hello"}\n\n')
            while self.app.engine.bus.hears(q):  # else it fell too far behind, and the page connects anew and loads everything again
                try:
                    batch = [q.get(timeout=15)]
                    while len(batch) < 500 and not q.empty():
                        batch.append(q.get_nowait())
                    self.wfile.write(b"".join(b"data: %s\n\n" % json.dumps(e).encode() for e in batch))
                except queue.Empty:
                    self.wfile.write(b": still here\n\n")


    def send_live(self, cid):
        """What the browser of a chat shows, one JSON object per line."""
        b = self.app.engine.browsers.get(cid)
        if not b:
            raise Refused(400, "The browser isn't running.")
        self.start(200, "application/x-ndjson")
        for message in b.watch():
            self.wfile.write(json.dumps(message).encode() + b"\n")


    def send_terminal(self, cid, columns, rows, again=False):
        """What the terminal in the container shows, one JSON object per line. Starts it when it isn't running, except for a page that was
        only hidden: that one gets what is left of it."""
        t = self.app.terminals.get(cid, start=not again, size=(columns, rows), ended=again)
        t.resize(columns, rows)
        self.start(200, "application/x-ndjson")
        with contextlib.closing(t.watch()) as messages:
            for message in messages:
                self.wfile.write(json.dumps(message).encode() + b"\n")


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def handle_error(self, request, address):  # a browser hung up or didn't speak HTTP: nothing to bother anyone with
        if not isinstance(sys.exception(), (ConnectionError, TimeoutError)):
            log.exception("a request from %s", address)


def serve(box, ready=None):
    """Run until stopped. ready(address) is called when the page can be opened."""
    app = App(box)
    with contextlib.suppress(SandboxError):
        app.engine.browsers.clean()
        for left in box._docker("ps", "-aq", "--filter", "label=qubane.look", check=False).stdout.decode().split():
            box._docker("rm", "-f", left, check=False)
    handler = type("QubaneHandler", (Handler,), {"app": app})
    server = Server(("127.0.0.1", app.port), handler)
    stop = threading.Event()

    def tidy():
        while not stop.wait(300):
            try:
                app.engine.tidy()
                app.links.refresh(6 * 3600)
            except Exception:
                log.exception("tidying up")
    threading.Thread(target=tidy, daemon=True).start()
    threading.Thread(target=box.images.prepare, daemon=True).start()
    threading.Thread(target=app.engine.schedule.run_forever, daemon=True).start()
    threading.Thread(target=app.engine.go_on, daemon=True).start()
    app.engine.servers.mend()
    try:
        if ready:
            ready(app.desktop.address)
        server.serve_forever()
    finally:
        stop.set()
        app.engine.schedule.stop.set()
        server.server_close()
        app.engine.close()
        app.desktop.close()
        app.terminals.close_all()
        app.engine.servers.shut()
        with contextlib.suppress(SandboxError):
            app.links.close()
        closing = [threading.Thread(target=app.engine.browsers.close, args=(cid,)) for cid in list(app.engine.browsers.running)]
        for t in closing:
            t.start()
        for t in closing:
            t.join(10)
