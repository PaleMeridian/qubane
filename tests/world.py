"""Qubane with stand-ins for everything it speaks to, in one command:

    python3 tests/world.py [--port N] [--data FOLDER] [--signed-out]

It prints the address of Qubane and that of a page of its own, on which you see what came in, and switch on what rarely happens: a
plan that is used up, a sign-in that ended, a service that is down. What a stand-in answers is said in the chat itself: see
directions.py. Qubane has N (1284 when you don't say), its page of stand-ins the port after that, and the stand-ins those after it.

--data keeps everything in that folder. Without it, all is gone at the end.
--signed-out begins as if Qubane was just installed. Otherwise Claude Code, Antigravity and the keys are there already.

Without Docker, fake_box.py plays the containers, as root or as any other user. This works: commands and those in the background, files,
documents and previews, the terminal, web apps in your browser, shared folders at every level with the review of changes, subagents,
MCP servers that are programs, and connections with everything about signing in. This doesn't, or not in the same way:
- the browser of a chat, because it needs its image
- installing system packages: it says that it did, but nothing is there
- the limits for memory, processors and disks, and the block of the home network
- "internet off" is only remembered. All chats have this computer's network, so two can't use the same port, and web pages at
  127.0.0.1 can be read from a chat, such as those of the stand-ins
- in a chat you are root, and the programs are those of this computer

By a program: GET /state on the page of stand-ins, and POST /switch with {"who": "Claude Code", "what": "plan used up", "on": true}.

Qubane can only connect to this computer here, whatever address you give it, so nothing reaches a real service by accident. That isn't so for what
runs in chats: commands, the tool that reads web pages, and MCP servers that are programs.

Qubane itself doesn't know about any of this: everything that is different is in World.connect()."""

import argparse
import contextlib
import http.client
import importlib
import ipaddress
import json
import logging
import os
import re
import shutil
import signal
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[0] = HERE  # instead of this folder

from qubane import antigravity, claude_code, sandbox, server  # noqa: E402
from qubane.grok import Grok  # noqa: E402
from qubane.llm import Anthropic  # noqa: E402
from qubane.openai import ChatGPT, OpenAI  # noqa: E402
from qubane.settings import DEFAULTS, Settings  # noqa: E402
from tests import fake_agy, fake_box, fake_claude, fake_claude_code  # noqa: E402
from tests.fake_docker import FakeDocker  # noqa: E402

# Name on the page, module, class, and what it's for. Those that aren't there (yet) are left out.
STANDINS = (("Anthropic API", "fake_claude", "FakeClaude", "Claude models with a key"), ("Claude Code", "fake_claude_code", "FakeClaudeCode", "Its address is the sign-in page"),
            ("Antigravity", "fake_agy", "FakeAgy", "Its address is the sign-in page"), ("OpenAI", "fake_openai", "FakeOpenAI", "The API with a key, and the sign-in with ChatGPT"),
            ("Grok", "fake_xai", "FakeXai", "The sign-in and the models"), ("Other services", "fake_compatible", "FakeCompatible", "Services that work like OpenAI's, each at a path of its own"),
            ("MCP servers", "fake_mcp", "FakeMCP", "Add one in Qubane by its address"), ("Web search", "fake_web", "FakeExa", "Exa"), ("Web pages", "fake_web", "FakeSite", "A site for the tools that read pages"))
SERVICES = (("ollama", "Ollama", ""), ("llamacpp", "llama.cpp", ""), ("openrouter", "OpenRouter", "key"))  # those of FakeCompatible that are connected from the start
SAID = ("requests", "seen", "asked")  # where stand-ins keep what came in


class World:
    def __init__(self, port, data=None, signed_out=False):
        self.port, self.signed_out = port, signed_out
        self.folder = tempfile.mkdtemp(prefix="qubane-world-")
        self.data = os.path.realpath(data or os.path.join(self.folder, "data"))
        self.fresh = not os.path.exists(os.path.join(self.data, "settings.json"))
        os.makedirs(os.path.join(self.data, "themes"), exist_ok=True)
        self.all, self.about, self.on, self.log, self.counted, self.undo = {}, {}, set(), [], {}, []
        try:
            for n, (name, module, kind, about) in enumerate(STANDINS):
                made = self.make(module, kind, port + 2 + n)
                if made:
                    self.all[name], self.about[name] = made, about
            self.fake = FakeDocker(self.folder, {"qubane-claude": self.all["Claude Code"], "qubane-antigravity": self.all["Antigravity"]})
            self.all["Docker"], self.about["Docker"] = self.fake, "Runs the programs behind Claude Code and Antigravity, and the commands of chats"
            self.fake.boxes = fake_box.Boxes(self.folder, self.fake.bin, self.data)
            self.connect()
            self.page = Page(self, port + 1)
            self.all_quiet = threading.Event()
            threading.Thread(target=self.watch, daemon=True).start()
        except BaseException:
            self.close()
            raise

    @staticmethod
    def make(module, kind, port):
        try:
            made = getattr(importlib.import_module("tests." + module), kind, None)
        except ModuleNotFoundError as e:
            if e.name != "tests." + module:
                raise
            return None
        if kind == "FakeClaude":
            return made(port=port, strict=True)
        try:
            return made and made(port=port)
        except TypeError:  # an older one that takes any port
            return made()

    def change(self, thing, name, value):
        """Change something of Qubane, until the end."""
        put, get = (thing.__setitem__, thing.__getitem__) if hasattr(thing, "keys") else (lambda *v: setattr(thing, *v), lambda n: getattr(thing, n))
        before = get(name)
        self.undo.append(lambda: put(name, before))
        put(name, value)

    def connect(self):
        """Everything that leads Qubane to the stand-ins."""
        there, saved = self.all, {}
        self.change(http.client.HTTPConnection, "connect", only_here(http.client.HTTPConnection.connect))
        self.change(os.environ, "PATH", self.fake.bin + ":" + os.environ["PATH"])
        self.change(sandbox, "HUBS", self.fake.boxes.hubs)
        api = there["Anthropic API"].url
        self.change(Anthropic, "home", api)
        self.change(DEFAULTS, "anthropic_url", api)
        saved.update(anthropic_url=api, web_port=self.port, min_free_gb=0.2)
        self.change(claude_code.ClaudeCode, "opens", fake_claude_code.OPENS)  # their pages have no https here
        self.change(antigravity.Antigravity, "opens", fake_agy.OPENS)
        keys = {"anthropic_key": fake_claude.KEY}
        if "OpenAI" in there:
            ai = there["OpenAI"].url
            for thing, name, value in ((OpenAI, "home", ai + "/v1"), (DEFAULTS, "openai_url", ai + "/v1"), (ChatGPT, "issuer", ai), (ChatGPT, "resource", ai + "/v1")):
                self.change(thing, name, value)
            saved["openai_url"], keys["openai_key"] = ai + "/v1", "key"
        if "Grok" in there:
            self.change(Grok, "issuer", there["Grok"].url)
            self.change(Grok, "resource", there["Grok"].url + "/v1")
        if "Web search" in there:
            self.change(DEFAULTS, "exa_url", there["Web search"].url)
            saved["exa_url"] = there["Web search"].url
        path = os.path.join(self.data, "settings.json")
        if not self.fresh:  # what you changed stays, but the addresses can be others now
            with open(path, encoding="utf-8") as f:
                old = json.load(f)
            saved = dict(old, **saved, services=[dict(s, url=re.sub(r"^http://127\.0\.0\.1:\d+", there["Other services"].url, s["url"])) if "Other services" in there else s for s in old.get("services", [])])
        elif not self.signed_out:
            saved.update(keys)
            if "Other services" in there:
                saved["services"] = [{"id": "other-%06x" % n, "name": name, "kind": "openai", "url": there["Other services"].at(at), "key": key} for n, (at, name, key) in enumerate(SERVICES)]
            for name, where, who in (("Claude Code", "claude-code", {"email": "me@example.com", "plan": "max"}), ("Antigravity", "antigravity", {"email": "me@example.com", "at": round(time.time())})):
                folder = os.path.join(self.data, where)
                there[name].sign_in(folder)
                with open(os.path.join(folder, "account.json"), "w", encoding="utf-8") as f:
                    json.dump(who, f)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(saved, f, indent=2)

    def run(self):
        """Qubane, until it's stopped."""
        logging.basicConfig(filename=os.path.join(self.data, "qubane.log"), level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        settings = Settings(self.data)

        def ready(address):
            print("Qubane      %s\nStand-ins   %s\nIts data    %s\n" % (address, self.page.url, self.data))
            for name, one in self.all.items():
                print("  %-15s %s" % (name, getattr(one, "url", "")))
            print("\nPress Ctrl+C to stop everything.", flush=True)
        server.serve(Box(settings), ready)

    def close(self):
        if hasattr(self, "page"):
            self.all_quiet.set()
            self.page.close()
        for one in reversed(list(self.all.values())):
            with contextlib.suppress(Exception):
                one.close()
        for back in reversed(self.undo):
            back()
        fake_box.let_go(self.folder, self.data)
        shutil.rmtree(self.folder, ignore_errors=True)

    # ---------------------------------------------------------------- the page

    def watch(self):
        """Notes when something came in. Every stand-in only keeps it in a list."""
        while not self.all_quiet.wait(0.2):
            for who, one in self.all.items():
                for name in SAID:
                    have = getattr(one, name, None)
                    if isinstance(have, list):
                        at = self.counted.get((who, name), 0)
                        for thing in have[at:]:
                            self.log.append({"n": len(self.log), "at": time.time(), "who": who, "what": summary(thing), "all": thing})
                        self.counted[who, name] = len(have)

    def state(self, since=0):
        return {"qubane": "http://localhost:%d/#key=%s" % (self.port, server.web_key(self.data)), "standins": [
            {"name": n, "about": self.about[n], "url": getattr(one, "url", ""), "more": dict((k, one.at(k)) for k in getattr(one, "kinds", ())), "switches": [{"name": s, "on": (n, s) in self.on} for s in getattr(one, "switches", {})]}
            for n, one in self.all.items()], "requests": [{k: r[k] for k in ("n", "at", "who", "what")} for r in self.log[since:][-200:]]}

    def switch(self, who, what, on):
        """One at a time for each stand-in, because most of them have room for one trouble. Slow goes along with all."""
        switches = self.all[who].switches
        for other in [w for n, w in self.on if n == who and w != what and "slow" not in (w, what)] if on else ():
            switches[other][1]()
            self.on.discard((who, other))
        switches[what][0 if on else 1]()
        (self.on.add if on else self.on.discard)((who, what))


class Box(sandbox.Sandbox):
    """The real thing, which asks fake_docker and the helper in fake_box. Only its disks have no size of their own to ask for."""

    def usage(self, cid):
        out = super().usage(cid)
        for which in ("workspace", "temp", "archive"):
            where = self._dir(cid, which)
            if os.path.isdir(where):
                used = sum(os.lstat(os.path.join(at, n)).st_size for at, _, names in os.walk(where) for n in names if os.path.lexists(os.path.join(at, n)))
                out[which] = {"used_mb": round(used / 1048576, 1), "total_mb": getattr(self.settings, which + "_mb")}
        return out


def only_here(connect):
    """Connections of Qubane, but only those that stay on this computer."""
    def near(name):
        try:
            return ipaddress.ip_address(name).is_loopback
        except ValueError:
            return name == "localhost" or name.endswith(".localhost")

    def checked(conn):
        if not all(near(name.strip("[]").lower()) for name in (conn.host, conn._tunnel_host) if name):  # the second one: through a proxy
            raise OSError("With the stand-ins, Qubane can only reach this computer")
        connect(conn)
    return checked


def summary(thing):
    """One line about something that came in, in whatever form the stand-in has it."""
    if not isinstance(thing, dict):
        return str(thing)[:160]
    body = thing.get("body") if isinstance(thing.get("body"), dict) else thing
    said = body.get("messages") or body.get("input") or body.get("prompt") or body.get("query") or body.get("method") or ""
    if isinstance(said, list):
        texts = re.findall(r'"(?:text|content)": "((?:[^"\\]|\\.)+)"', json.dumps(said[-1], ensure_ascii=False)) if said else []
        said = texts[-1] if texts else json.dumps(said[-1:], ensure_ascii=False)
    parts = [thing.get("kind"), thing.get("path"), body.get("model"), str(said)[:110], "-> %s" % (thing["answer"],) if "answer" in thing else ""]
    return "  ".join(str(p) for p in parts if p)[:260]



PAGE = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Stand-ins</title>
<style>:root{color-scheme:light dark}body{font:14px/1.45 system-ui;margin:24px auto;max-width:1100px;padding:0 16px}h1{font-size:20px}h2{font-size:15px;margin:0}section{border-top:1px solid #8885;padding:10px 0}
section p{margin:2px 0 6px;opacity:.75;overflow-wrap:anywhere}button{font:inherit;padding:2px 10px;margin:2px;border-radius:6px;border:1px solid #8888;background:none;cursor:pointer}button.on{background:#c33;color:#fff;border-color:#c33}
summary{cursor:pointer;overflow-wrap:anywhere}time,summary b{opacity:.7;font-weight:normal;margin-right:8px}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#8882;padding:8px;max-height:60vh;overflow:auto}</style>
<h1>Stand-ins</h1><p><a id="qubane" target="_blank">Open Qubane</a>. In a chat, lines that start with ! say what the answer is, such as <code>!think Hm.</code>, <code>!tool shell {"command": "ls"}</code>, <code>!next</code>, <code>!error 529 overloaded_error Busy</code>: see tests/directions.py.</p>
<div id="all"></div><h1>What came in</h1><div id="log"></div>
<script>
const $ = (tag, more = {}, ...inside) => { const e = Object.assign(document.createElement(tag), more); e.append(...inside); return e; };
let since = 0, before = "";
async function look() {
  try {
    const s = await (await fetch("state?since=" + since)).json(), now = JSON.stringify(s.standins);
    qubane.href = s.qubane;
    if (now !== before) all.replaceChildren(...s.standins.map((one) => $("section", {}, $("h2", { textContent: one.name }), $("p", {}, one.about + (one.url ? ": " + one.url : "")),
      Object.keys(one.more).length ? $("details", {}, $("summary", { textContent: "Addresses" }), $("pre", { textContent: Object.values(one.more).join("\\n") })) : "",
      ...one.switches.map((w) => { const b = $("button", { textContent: w.name, className: w.on ? "on" : "", onclick: async () => { await fetch("switch", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ who: one.name, what: w.name, on: !w.on }) }); look(); } }); b.ariaPressed = w.on; return b; }))));
    before = now;
    for (const r of s.requests) {
      since = r.n + 1;
      const d = $("details", { ontoggle: async () => { if (d.open && !d.querySelector("pre")) d.append($("pre", { textContent: await (await fetch("request?n=" + r.n)).text() })); } }, $("summary", {}, $("time", { textContent: new Date(r.at * 1000).toLocaleTimeString() }), $("b", { textContent: r.who }), r.what));
      log.prepend(d);
    }
  } catch {}
}
look(); setInterval(look, 1000);
</script></html>"""


class Page:
    def __init__(self, world, port):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, data, kind="application/json", status=200):
                raw = data.encode() if isinstance(data, str) else json.dumps(data).encode()
                self.send_response(status)
                self.send_header("content-type", kind + "; charset=utf-8")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                path, _, query = self.path.partition("?")
                n = int((re.search(r"(?:since|n)=(\d+)", query) or [0, 0])[1])
                if path == "/":
                    return self.answer(PAGE, "text/html")
                if path == "/state":
                    return self.answer(world.state(n))
                if path == "/request" and n < len(world.log):
                    return self.answer(json.dumps(world.log[n]["all"], indent=2, ensure_ascii=False, default=str), "text/plain")
                self.answer({"error": "There is nothing here."}, status=404)

            def do_POST(self):
                if self.path != "/switch" or self.headers.get("content-type") != "application/json":  # so no other page can do it
                    return self.answer({"error": "There is nothing here."}, status=404)
                try:
                    m = json.loads(self.rfile.read(int(self.headers["content-length"])))
                    world.switch(m["who"], m["what"], bool(m["on"]))
                except (KeyError, ValueError, TypeError) as e:
                    return self.answer({"error": "%s: %s" % (type(e).__name__, e)}, status=400)
                self.answer(world.state(len(world.log)))
        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True
        self.url = "http://127.0.0.1:%d/" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def stop(*_):
    raise KeyboardInterrupt


def main():
    p = argparse.ArgumentParser(description="Qubane with stand-ins for everything it speaks to.")
    p.add_argument("--port", type=int, default=1284, help="Qubane's port. The ones after it are for the stand-ins")
    p.add_argument("--data", help="keep Qubane's data in this folder")
    p.add_argument("--signed-out", action="store_true", help="begin without any connection")
    args = p.parse_args()
    fake_box.apart()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    world = None
    try:
        world = World(args.port, args.data, args.signed_out)
        world.run()
    except KeyboardInterrupt:
        print("\nStopping.", flush=True)
    except OSError as e:
        sys.exit("It could not start: %s. Is something else using the ports from %d on? Choose others with --port." % (e, args.port))
    finally:
        for s in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(s, signal.SIG_IGN)
        if world:
            world.close()


if __name__ == "__main__":
    main()
