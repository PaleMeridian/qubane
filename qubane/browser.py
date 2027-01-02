"""A real browser (Camoucat, a Firefox) that the model uses, and that you can watch and take over.

It runs in a container of its own beside the chat's, with the same limits and the same network (so with the block of your
home network, and with web apps in the chat's container at localhost), but without your folders or the workspace.
It is controlled through the pipes of "docker run", so nothing inside a container can reach the controls,
and it ends by itself when Qubane does. The messages are those of Juggler, the control that is built into Camoucat."""

import contextlib
import difflib
import itertools
import json
import logging
import os
import posixpath
import queue
import re
import subprocess
import threading
import time
import types

from .sandbox import SECCOMP, SandboxError

log = logging.getLogger("qubane")
WIDTH, HEIGHT = 1280, 800
NARROWEST = 800             # in a narrower panel the page is shown smaller instead, or many sites would switch to their phone version
WIDEST, HIGHEST = 2400, 1300  # it has to fit on the monitor that the browser says it has
LONGEST_WAIT = 600          # how long an action of the model waits while you have control, before the model is told
MOST_DOWNLOAD = 200 << 20
# Where a download goes: never over an earlier one. /workspace can be read-only for a subagent.
FREE_NAME = """for d in /workspace/downloads /tmp/downloads; do mkdir -p "$d" 2>/dev/null && [ -w "$d" ] && break; done
p="$d/$1$2"; n=2; while [ -e "$p" ] || [ -L "$p" ]; do p="$d/$1 ($n)$2"; n=$((n+1)); done; echo "$p" """
MOST_MESSAGE = 64 << 20
MOST_TABS = 30
SHORT = 4000                # how much of what changed the model is told
# Camoucat's launcher makes up a believable PC. Its window size is left out, or the browser would stay at that size for ever.
START = r"""
import json, os, sys, warnings
warnings.simplefilter("ignore")
for name in "home", "profile", "downloads", "uploads":
    os.makedirs("/tmp/" + name, exist_ok=True)
from camoucat.fingerprints import Screen, generate_fingerprint
from camoucat.utils import launch_options
monitor = Screen(min_width=2560, min_height=1440)
who = generate_fingerprint(os="windows", screen=monitor)
for name in "innerWidth", "innerHeight", "outerWidth", "outerHeight", "screenX", "screenY":
    who["window"].pop(name, None)
start = launch_options(headless=True, os="windows", screen=monitor, fingerprint=who, main_world_eval=True, executable_path="/opt/camoucat/camoucat-bin", i_know_what_im_doing=True)
with open("/tmp/profile/user.js", "w") as f:
    for name, value in dict(start["firefox_user_prefs"], **{"pdfjs.disabled": True, "signon.rememberSignons": False, "network.security.ports.banned.override": "1-65535"}).items():
        f.write("user_pref(%s, %s);\n" % (json.dumps(name), json.dumps(value)))
os.dup2(0, 3)  # where it reads and writes the messages
os.dup2(1, 4)
nothing = os.open("/dev/null", os.O_RDWR)
os.dup2(nothing, 0)
os.dup2(nothing, 1)
os.dup2(nothing, 2)
os.execve(start["executable_path"], [start["executable_path"], *start["args"], "-no-remote", "-headless", "-profile", "/tmp/profile", "-juggler-pipe", "-silent"], {k: str(v) for k, v in start["env"].items()})
"""

# Runs in a world of its own in each frame, where the page's scripts can't see or change it.
LOOK = r"""
(() => {
if (globalThis.qubane) return;
const found = new Map(), numbers = new WeakMap();
const ROLES = new Set(["button","link","checkbox","radio","tab","menuitem","menuitemcheckbox","menuitemradio","option","switch","combobox","textbox","searchbox","slider","spinbutton","treeitem"]);
const BLOCK = new Set(["P","DIV","SECTION","ARTICLE","MAIN","HEADER","FOOTER","NAV","ASIDE","UL","OL","LI","TABLE","TR","FORM","FIELDSET","BLOCKQUOTE","PRE","H1","H2","H3","H4","H5","H6","DL","DT","DD","FIGURE","HR","DETAILS","SUMMARY","DIALOG","ADDRESS","LEGEND"]);
const SKIP = new Set(["SCRIPT","STYLE","NOSCRIPT","TEMPLATE","HEAD","IFRAME","OBJECT","EMBED","CANVAS","VIDEO","AUDIO","SVG","svg","OPTION","DATALIST"]);
const clean = (t, most = 150) => { t = String(t || "").replace(/\s+/g, " ").trim(); return t.length > most ? t.slice(0, most) + "..." : t; };
const labelOf = (e) => {
  const by = (e.getAttribute("aria-labelledby") || "").split(/\s+/).filter(Boolean).map((id) => e.getRootNode().getElementById?.(id)?.innerText || "").join(" ");
  return clean(e.getAttribute("aria-label") || by || (e.labels && [...e.labels].map((l) => l.innerText).join(" ")) || "");
};
const role = (e) => {
  const given = e.getAttribute("role");
  if (e.tagName === "A" && e.href) return "link";
  if (e.tagName === "BUTTON" || e.tagName === "SUMMARY") return given && ROLES.has(given) ? given : "button";
  if (e.tagName === "SELECT") return "select";
  if (e.tagName === "TEXTAREA") return "textbox";
  if (e.tagName === "INPUT") return { hidden: "", checkbox: "checkbox", radio: "radio", submit: "button", button: "button", reset: "button", image: "button", file: "file", range: "slider", password: "password", search: "searchbox" }[e.type] ?? (e.type === "text" ? "textbox" : e.type);
  if (e.isContentEditable && !e.parentElement?.isContentEditable) return "textbox";
  if (ROLES.has(given)) return given;
  if (e.hasAttribute("onclick")) return "clickable";
  return "";
};
const visibleRect = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
function describe(e, kind, n) {
  let name = labelOf(e), extra = "";
  if (/^(textbox|searchbox|password|email|tel|url|number|date|time|month|week|datetime-local|color|slider)$/.test(kind)) {
    name ||= clean(e.placeholder || e.title || e.name || e.id);
    const value = e.isContentEditable ? e.innerText : e.value;
    if (value) extra = kind === "password" ? " (filled in)" : ' = "' + clean(value, 300) + '"';
  } else if (kind === "select") {
    name ||= clean(e.name || e.title);
    const all = [...e.options].map((o) => clean(o.text, 60));
    extra = ' = "' + [...e.selectedOptions].map((o) => clean(o.text, 60)).join(", ") + '" (choices: ' + all.slice(0, 40).join(", ") + (all.length > 40 ? ", and " + (all.length - 40) + " more" : "") + ")";
  } else if (kind === "file") { name ||= clean(e.name); extra = e.files.length ? " (" + e.files.length + " chosen)" : ""; }
  else name ||= clean(e.tagName === "INPUT" ? e.value || e.alt || e.name : e.innerText) || clean([...e.querySelectorAll("img[alt], svg title")].map((i) => i.alt || i.textContent).join(" ")) || clean(e.title);
  const on = e.checked ?? (e.getAttribute("aria-checked") === "true" || e.getAttribute("aria-selected") === "true" || e.getAttribute("aria-pressed") === "true");
  if (/checkbox|radio|switch|tab|option|menuitem/.test(kind) ? on : e.getAttribute("aria-pressed") === "true") extra += " (on)";
  if (e.disabled || e.getAttribute("aria-disabled") === "true") extra += " (disabled)";
  if (e.getAttribute("aria-expanded")) extra += e.getAttribute("aria-expanded") === "true" ? " (open)" : " (closed)";
  if (e.getRootNode().activeElement === e && kind !== "link") extra += " (focus)";
  return "[" + n + " " + kind + (name ? ' "' + name + '"' : "") + extra + "]";
}
globalThis.qubane = {
  get(n) { const e = found.get(n)?.deref(); return e && e.isConnected ? e : null; },
  look(next) {
    const out = [], refs = [];
    let size = 0;
    const put = (t) => { out.push(t); size += t.length; };
    const ref = (e) => { let n = numbers.get(e); if (!n) { n = next++; numbers.set(e, n); found.set(n, new WeakRef(e)); } refs.push(n); return n; };
    const walk = (node, seen, hand, pre) => {
      if (size > 400000) return;
      if (node.nodeType === 3) { if (seen) put(pre ? node.data : node.data.replace(/\s+/g, " ")); return; }
      if (node.nodeType !== 1) return;
      const e = node, tag = e.tagName;
      if (tag === "IFRAME") { put("\n(a frame, shown below)\n"); return; }
      if (SKIP.has(tag)) { if (tag === "CANVAS" && visibleRect(e)) put(" (a canvas: use screenshot) "); else if (tag === "svg") { const t = clean(e.getAttribute("aria-label") || ""); if (t) put(" " + t + " "); } return; }
      const s = getComputedStyle(e);
      if (s.display === "none" || e.checkVisibility && s.display !== "contents" && !e.checkVisibility()) return;
      const shown = s.visibility === "visible";
      if (tag === "BR") { put("\n"); return; }
      if (tag === "IMG") { if (shown && e.alt) put(" (picture: " + clean(e.alt) + ") "); return; }
      let kind = shown ? role(e) : "";
      const pointer = s.cursor === "pointer";
      if (!kind && shown && pointer && !hand && tag !== "LABEL" && visibleRect(e) && !e.querySelector("a[href],button,input,select,textarea,[role=button],[role=link]")) kind = "clickable";
      const block = BLOCK.has(tag) || /^(block|flex|grid|table|list-item)$/.test(s.display);
      if (block) put("\n");
      if (kind) {
        const inner = e.querySelector("a[href],button,input,select,textarea,[role=button],[role=link],[role=checkbox]"), long = (e.innerText || "").length > 150;
        const plain = /^(textbox|searchbox|password|select|file|slider|email|tel|url|number)$/.test(kind) || tag === "INPUT";
        if (plain || !inner && !long) { put(" " + describe(e, kind, ref(e)) + " "); if (block) put("\n"); return; }
        put(" [" + ref(e) + " " + kind + (labelOf(e) ? ' "' + labelOf(e) + '"' : "") + "] ");
      }
      if (/^H[1-6]$/.test(tag)) put("#".repeat(+tag[1]) + " ");
      else if (tag === "LI") put("- ");
      else if (tag === "TD" || tag === "TH") put(" | ");
      else if (tag === "HR") put("---");
      const inside = tag === "SLOT" && e.assignedNodes().length ? e.assignedNodes() : (e.shadowRoot || e).childNodes;
      for (const c of inside) walk(c, shown, pointer, pre || /^pre/.test(s.whiteSpace));
      if (block) put("\n");
    };
    if (document.body) walk(document.body, true, false, false);
    const text = out.join("").replace(/[ \t]*\n[ \t]*/g, "\n").replace(/[ \t]{2,}/g, " ").replace(/\n{3,}/g, "\n\n").trim();
    const top = document.scrollingElement || document.documentElement;
    return { text, next, refs, url: location.href, title: document.title.slice(0, 300), y: Math.round(scrollY), height: top ? top.scrollHeight : 0, view: innerHeight };
  },
  target(e) {  // the thing to click when the element itself can't be: a checkbox drawn by its label
    if (visibleRect(e)) return e;
    const l = e.labels && [...e.labels].find(visibleRect);
    return l || (e.parentElement && visibleRect(e.parentElement) && /^(INPUT)$/.test(e.tagName) ? e.parentElement : e);
  },
  covered(e, target) {
    const r = target.getClientRects()[0] || target.getBoundingClientRect(), x = Math.min(innerWidth - 1, Math.max(0, r.x + r.width / 2)), y = Math.min(innerHeight - 1, Math.max(0, r.y + r.height / 2));
    let hit = document.elementFromPoint(x, y);
    while (hit?.shadowRoot) { const deeper = hit.shadowRoot.elementFromPoint(x, y); if (!deeper || deeper === hit) break; hit = deeper; }
    for (let up = hit; up; up = up.parentNode || up.host) if (up === target || up === e || up.control === e) return "";
    for (let up = target; up; up = up.parentNode || up.host) if (up === hit) return "";
    return hit ? hit.tagName.toLowerCase() + (hit.id ? "#" + hit.id : "") + ' "' + clean(hit.innerText, 60) + '"' : "";
  },
  ready(e, replace) {
    e.focus();
    if (!replace) { if (e.setSelectionRange && /^(text|search|url|tel|password|textarea)$/.test(e.type)) e.setSelectionRange(e.value.length, e.value.length); return; }
    if (e.select && e.tagName !== "SELECT") e.select();
    else if (e.isContentEditable) { const s = getSelection(), r = document.createRange(); r.selectNodeContents(e); s.removeAllRanges(); s.addRange(r); }
  },
  set(e, value) {  // date, time, colour and slider fields don't take typed text as it is
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(e, value);
    e.dispatchEvent(new Event("input", { bubbles: true })); e.dispatchEvent(new Event("change", { bubbles: true }));
    return e.value;
  },
  choices(e) { const r = e.getBoundingClientRect(); return { width: r.width, choices: [...e.options].map((o, n) => ({ n, text: o.text, on: o.selected, off: o.disabled })) }; },
  choose(e, wanted) {
    const all = [...e.options], word = (t) => clean(t, 1000).toLowerCase();
    const o = typeof wanted === "number" ? all[wanted] : all.find((o) => o.value === wanted || clean(o.text, 1000) === wanted) || all.find((o) => word(o.text) === word(wanted)) || all.find((o) => word(o.text).includes(word(wanted)));
    if (!o) return null;
    if (e.multiple) o.selected = !o.selected; else e.selectedIndex = o.index;
    e.dispatchEvent(new Event("input", { bubbles: true })); e.dispatchEvent(new Event("change", { bubbles: true }));
    return clean(o.text);
  },
  at(x, y) {
    let e = document.elementFromPoint(x, y);
    while (e?.shadowRoot) { const deeper = e.shadowRoot.elementFromPoint(x, y); if (!deeper || deeper === e) break; e = deeper; }
    return e;
  },
  corner(e) {  // where the page inside a frame starts, or null for anything else
    if (!/^I?FRAME$/.test(e.tagName)) return null;
    const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return [r.x + e.clientLeft + parseFloat(s.paddingLeft), r.y + e.clientTop + parseFloat(s.paddingTop)];
  },
  list(e) { e = e.closest?.("select"); return e && !e.disabled && e.size < 2 && !e.multiple ? (e.focus(), this.choices(e)) : null; },
  copied() {
    const e = document.activeElement;
    if (e && e.type !== "password" && typeof e.selectionStart === "number") return e.value.slice(e.selectionStart, e.selectionEnd);
    return String(getSelection());
  },
};
})()
"""
KEYS = {"Enter": ("Enter", 13), "Tab": ("Tab", 9), "Escape": ("Escape", 27), "Backspace": ("Backspace", 8), "Delete": ("Delete", 46), "Space": ("Space", 32), "ArrowLeft": ("ArrowLeft", 37), "ArrowUp": ("ArrowUp", 38),
        "ArrowRight": ("ArrowRight", 39), "ArrowDown": ("ArrowDown", 40), "Home": ("Home", 36), "End": ("End", 35), "PageUp": ("PageUp", 33), "PageDown": ("PageDown", 34), "Insert": ("Insert", 45)}
KEYS.update({"F%d" % n: ("F%d" % n, 111 + n) for n in range(1, 13)})
MODS = {"alt": 1, "control": 2, "ctrl": 2, "meta": 4, "cmd": 4, "shift": 8}
HOLD = ((1, "Alt", "AltLeft", 18), (2, "Control", "ControlLeft", 17), (4, "Meta", "MetaLeft", 91), (8, "Shift", "ShiftLeft", 16))
BUTTONS = {"left": (0, 1), "right": (2, 2), "middle": (1, 4)}  # its number, and what stands for it while it's held


class Trouble(SandboxError):
    """Something in the browser didn't work. The text is for the model or the user."""


class Taken(Exception):
    """The user took control in the middle of an action."""


class Stopped(Exception):
    """The user pressed stop while the model's action waited for the browser."""


class Stuck(Trouble):
    def __init__(self):
        super().__init__("The page doesn't react. A script in it may be running without end, also one of yours. Close its tab with the action close, and then open the page again.")


class Gone(Trouble):
    def __init__(self):
        super().__init__("The browser was closed. It starts again when you open a page.")


class Tab:
    def __init__(self, target, session):
        self.target, self.session, self.url, self.title = target, session, "about:blank", ""
        self.main, self.frames, self.worlds = None, {}, {}  # its frames with their addresses, and Qubane's world in each
        self.loading, self.requests, self.dialog, self.chooser = False, {}, None, None
        self.refs, self.console, self.size, self.ended = {}, [], None, {}  # ended: how the pages that were asked for came out
        self.held, self.scripted = 0, False  # scripted: the model ran a script in this page, which can go on after you took control
        self.seen, self.pictured = None, None  # the page's text as the model knows it, and the size of its last picture


class Browser:
    """One running browser. All times and orders of events are kept by the thread that reads its answers."""

    def __init__(self, box, cid, where, memory):
        self.box, self.cid, self.where = box, cid, where
        self.name = box.container(cid) + "-browser"
        self.net = self.instance()
        box._docker("rm", "-f", self.name, check=False)
        self.proc = subprocess.Popen(
            ["docker", "run", "-i", "--rm", "--pull", "never", "--name", self.name, "--label", "qubane.browser=" + cid, "--network", "container:" + box.container(where), "--log-driver", "none", "--init",
             "--user", "%d:%d" % (box.uid, box.gid), "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--security-opt", "seccomp=" + SECCOMP, "--read-only",
             "--tmpfs", "/tmp:size=1g,mode=1777", "--shm-size", "512m", "--memory", memory, "--memory-swap", memory, "--cpus", "%g" % box.limits(cid)[1], "--pids-limit", "1024",
             "--env", "HOME=/tmp/home", "--env", "TZ=" + time_zone(), "--workdir", "/tmp", box.settings.browser_image, "/opt/launcher/bin/python", "-c", START],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.numbers, self.writing, self.answers = itertools.count(1), threading.Lock(), {}
        self.tabs, self.active, self.next_ref = [], None, 1
        self.size, self.view, self.fixed = (WIDTH, HEIGHT), None, False  # view: the panel you watch it in. fixed: the model chose the size
        self.human, self.blocked, self.pressed = False, False, None  # who has control; whether the model is waiting for it
        self.hands, self.down = threading.RLock(), {}  # hands: held while something you did is passed on. down: the keys and the mouse button that you hold
        self.changed, self.version, self.back = threading.Condition(), 0, threading.Event()
        self.viewers, self.frame, self.frames, self.casting, self.film = 0, None, 0, None, threading.RLock()
        self.downloads, self.messages, self.closed, self.stderr = {}, [], False, []
        self.asking, self.sent = None, 0  # sent: how much of the model's got through
        self.own = threading.local()  # own.cancel: set when the user stops the model's action, which this thread does
        self.back.set()
        threading.Thread(target=self._read, daemon=True).start()
        errors = threading.Thread(target=lambda: self.stderr.extend(self.proc.stderr.read(4000).decode("utf-8", "replace").splitlines()[-5:]) or self.proc.stderr.read(), daemon=True)
        errors.start()
        try:
            self.call("Browser.enable", {"attachToDefaultContext": True, "userPrefs": []}, timeout=60)
            self.call("Browser.setDownloadOptions", {"downloadOptions": {"behavior": "saveToDisk", "downloadsDir": "/tmp/downloads"}})
            self.call("Browser.setInitScripts", {"scripts": [{"script": LOOK, "worldName": "qubane"}]})
            self.call("Browser.newPage")
            end = time.time() + 15
            while not self.tabs or not self.tabs[0].worlds:
                if time.time() > end or self.closed:
                    raise Gone
                time.sleep(0.02)
        except SandboxError:
            self.close()
            errors.join(2)
            text = " ".join(self.stderr)
            raise Trouble("The browser could not start. %s" % ("Its image is missing." if "No such image" in text or "not found" in text else text[-400:]))

    def instance(self):
        return self.box._docker("container", "inspect", "-f", "{{.Id}} {{.State.StartedAt}} {{.State.Running}}", self.box.container(self.where)).stdout.decode().strip()

    def alive(self):
        return not self.closed and self.proc.poll() is None

    def close(self):
        def end():
            with contextlib.suppress(OSError, ValueError):
                self.proc.stdin.close()  # this waits when something is stuck in the pipe
        threading.Thread(target=end, daemon=True).start()
        try:
            self.proc.wait(3)
        except subprocess.TimeoutExpired:
            self.box._docker("rm", "-f", self.name, check=False)
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(5)
        self.back.set()

    # ---------------------------------------------------------------- talking with it

    def post(self, method, params=None, tab=None, agent=False, n=None):
        """Send without waiting for the answer. agent: only while the user doesn't have control."""
        message = {"id": n or next(self.numbers), "method": method, "params": params or {}}
        if tab:
            message["sessionId"] = tab.session
        data = json.dumps(message).encode() + b"\0"
        with self.writing:
            if agent and self.human:
                raise Taken
            self.sent += agent
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (OSError, ValueError):
                raise Gone

    def check_stop(self):
        if (cancel := getattr(self.own, "cancel", None)) is not None and cancel.is_set():
            raise Stopped

    def call(self, method, params=None, tab=None, agent=False, timeout=30, dialog=False):
        """Send, and wait for the answer. dialog: something that opens one may never get an answer, so don't wait then."""
        n, answer = next(self.numbers), queue.Queue()
        self.answers[n] = answer
        end = time.time() + timeout
        try:
            self.post(method, params, tab, agent, n)
            while True:
                if self.closed:
                    raise Gone
                try:
                    result = answer.get(timeout=max(0.01, min(0.1 if dialog else 0.3, end - time.time())))
                    break
                except queue.Empty:
                    if dialog and tab.dialog:
                        return None
                    self.check_stop()
                    if time.time() >= end:
                        raise Stuck if tab and not tab.dialog else Trouble("The page waits for an answer to its dialog." if tab else "The browser doesn't answer.")
        finally:
            self.answers.pop(n, None)
        if result is None:
            raise Gone
        if "error" in result:
            raise Trouble(str(result["error"].get("message", "The browser refused.")).split("\n")[0][:500])
        return result.get("result") or {}

    def _read(self):
        out, parts, size = self.proc.stdout, [], 0
        try:
            while data := out.read1(1 << 20):
                *whole, rest = data.split(b"\0")
                if whole:
                    whole[0], parts, size = b"".join(parts) + whole[0], [], 0
                parts.append(rest)
                size += len(rest)
                if size > MOST_MESSAGE:  # a page can make these as large as it likes
                    self.proc.kill()
                    break
                for raw in whole:
                    message = json.loads(raw)
                    if "id" in message:
                        waiting = self.answers.get(message["id"])
                        if waiting:
                            waiting.put(message)
                    else:
                        try:
                            self._event(message["method"], message.get("params") or {}, message.get("sessionId"))
                        except Gone:
                            raise
                        except Exception:
                            log.exception("browser event %s", message["method"])
        except (OSError, ValueError, Gone):
            pass
        self.closed = True
        for waiting in list(self.answers.values()):
            waiting.put(None)
        self.touch()

    def touch(self):
        with self.changed:
            self.version += 1
            self.changed.notify_all()

    def _event(self, method, p, session):
        """Runs in the reading thread, so it must not wait for answers."""
        if method == "Browser.attachedToTarget":
            tab = Tab(p["targetInfo"]["targetId"], p["sessionId"])
            self.post("Page.setInterceptFileChooserDialog", {"enabled": True}, tab)
            self.tabs.append(tab)
            if len(self.tabs) > MOST_TABS:
                self.post("Page.close", {}, tab)
            return self._show(tab)
        if method == "Browser.downloadCreated":
            name = re.sub(r"[^\w .()-]", "_", p["suggestedFileName"])[-120:].strip(" .") or "download"
            busy = sum(d["state"] in ("running", "saving") for d in self.downloads.values())
            self.downloads[p["uuid"]] = d = {"name": name, "state": "running"}
            for tab in self.tabs:
                if tab.target == p.get("pageTargetId"):
                    tab.loading = False  # the page stays as it was
            for old in [g for g, x in self.downloads.items() if x["state"] in ("done", "failed")][:-50]:
                del self.downloads[old]
            if busy > 5:
                d.update(state="failed", why="there are too many at once")
                self.post("Browser.cancelDownload", {"uuid": p["uuid"]})
            else:
                threading.Thread(target=self._watch_download, args=(p["uuid"], d), daemon=True).start()
            return self.touch()
        if method == "Browser.downloadFinished":
            d = self.downloads.get(p["uuid"])
            if d and d["state"] == "running":
                if p.get("canceled") or p.get("error"):
                    d.update(state="failed", why="it broke off")
                else:
                    d["state"] = "saving"
                    threading.Thread(target=self._save_download, args=(p["uuid"], d), daemon=True).start()
                self.touch()
            return
        tab = next((t for t in self.tabs if t.session == (session or p.get("sessionId"))), None)
        if not tab:
            return
        if method in ("Browser.detachedFromTarget", "Page.crashed"):
            if method == "Page.crashed":
                self.messages = self.messages[-9:] + ["The page %s crashed." % tab.url[:300]]
                self.post("Page.close", {}, tab)
            self.tabs.remove(tab)
            if not self.tabs:
                self.post("Browser.newPage")
            elif tab is self.active:
                self._show(self.tabs[-1])
            self.touch()
        elif method == "Page.screencastFrame":
            if self.casting and tab is self.casting[0]:
                if self.frame and self.frame["data"] == p["data"]:  # it films all the time, also when nothing moves. So slow it down then
                    later = threading.Timer(0.03 if self.human else 0.12, self._film_on, (tab,))
                    later.daemon = True
                    return later.start()
                with self.changed:
                    self.frames += 1
                    self.frame = {"n": self.frames, "data": p["data"], "ack": tab}
                    self.changed.notify_all()
        elif method == "Page.frameAttached":
            tab.frames[p["frameId"]] = ""
            if not p.get("parentFrameId"):
                tab.main = p["frameId"]
        elif method == "Page.frameDetached":
            tab.frames.pop(p["frameId"], None)
            tab.worlds.pop(p["frameId"], None)
        elif method == "Runtime.executionContextCreated":
            about = p.get("auxData") or {}
            if about.get("name", "") in ("", "qubane") and about.get("frameId"):
                tab.worlds.setdefault(about["frameId"], {})[about.get("name", "")] = p["executionContextId"]
        elif method == "Runtime.executionContextDestroyed":
            for worlds in list(tab.worlds.values()):
                for name in [k for k, v in worlds.items() if v == p["executionContextId"]]:
                    del worlds[name]
        elif method == "Runtime.executionContextsCleared":
            tab.worlds.clear()
        elif method == "Page.navigationStarted":
            if p["frameId"] == tab.main:
                tab.loading = True
                self.touch()
        elif method in ("Page.navigationCommitted", "Page.navigationAborted"):
            done = method.endswith("Committed")
            if p.get("navigationId"):
                tab.ended[p["navigationId"]] = None if done else p.get("errorText") or "it broke off"
                for old in list(tab.ended)[:-50]:
                    del tab.ended[old]
            if done:
                tab.frames[p["frameId"]] = p["url"][:2000]
            if p["frameId"] == tab.main:
                if done:
                    tab.url, tab.requests, tab.scripted, tab.seen = p["url"][:2000], {}, False, None
                    tab.refs, tab.console, tab.chooser = {}, [], None
                else:
                    tab.loading = False
                self.touch()
        elif method == "Page.sameDocumentNavigation":
            tab.frames[p["frameId"]] = p["url"][:2000]
            if p["frameId"] == tab.main:
                tab.url = p["url"][:2000]
                self._ask_title(tab)
                self.touch()
        elif method == "Page.eventFired":
            if p["frameId"] == tab.main:
                tab.loading = tab.loading and p["name"] != "load"
                self._ask_title(tab)
                self.touch()
        elif method == "Page.dialogOpened":
            if p["type"] == "beforeunload" or p["type"] == "alert" and not self.human:  # nothing to decide
                self.post("Page.handleDialog", {"dialogId": p["dialogId"], "accept": True}, tab)
                if p["type"] == "alert":
                    self.messages = self.messages[-9:] + ["The page showed a message: %s" % p["message"][:1000]]
            else:
                tab.dialog = {"id": p["dialogId"], "kind": p["type"], "text": p["message"][:2000], "value": p.get("defaultValue") or ""}
                self.touch()
        elif method == "Page.dialogClosed":
            tab.dialog = None
            self.touch()
        elif method == "Page.fileChooserOpened":
            frame = next((f for f, worlds in tab.worlds.items() if p["executionContextId"] in worlds.values()), tab.main)
            threading.Thread(target=self._chooser, args=(tab, (frame, p["executionContextId"], p["element"]["objectId"])), daemon=True).start()
        elif method == "Network.requestWillBeSent":
            tab.requests[p["requestId"]] = time.time()
            tab.requests.pop(p.get("redirectedFrom"), None)
        elif method in ("Network.requestFinished", "Network.requestFailed"):
            tab.requests.pop(p["requestId"], None)
        elif method == "Runtime.console":
            if not str((p["args"] or [{}])[0].get("value", "")).startswith('[JavaScript Warning: "This page is in Quirks Mode'):
                tab.console = tab.console[-199:] + [(p["type"], p["args"], p["executionContextId"])]
        elif method == "Page.uncaughtError":
            at = p.get("location") or {}
            tab.console = tab.console[-199:] + [("error", [{"value": "%s (line %s of %s)" % (p["message"][:2000], at.get("lineNumber", 0) + 1, (at.get("url") or "the page")[:300])}], None)]

    def _chooser(self, tab, thing):
        many = True
        with contextlib.suppress(Trouble):
            many = bool(self.on(tab, thing, "(e) => e.multiple"))
        tab.chooser = {"thing": thing, "many": many}
        self.touch()

    def _ask_title(self, tab):
        """Without waiting: the answer comes to the reading thread, like events."""
        world = tab.worlds.get(tab.main, {}).get("qubane")
        if not world:
            return
        n = next(self.numbers)

        def put(message):
            self.answers.pop(n, None)
            title = ((message or {}).get("result") or {}).get("result", {}).get("value")
            if isinstance(title, str) and title != tab.title:
                tab.title = title
                self.touch()
        self.answers[n] = types.SimpleNamespace(put=put)
        self.post("Runtime.evaluate", {"executionContextId": world, "expression": "document.title.slice(0, 300)", "returnByValue": True}, tab, n=n)

    # ---------------------------------------------------------------- its size, and the pictures

    def _size(self, tab):
        if tab.size != self.size:
            tab.size = self.size
            self.post("Page.setViewportSize", {"viewportSize": {"width": tab.size[0], "height": tab.size[1]}}, tab)

    def fit(self, view=None, fixed=None):
        """view: how large the panel is that you watch it in. The browser fills it, unless the model chose a size."""
        with self.film:
            self.view = view or self.view
            self.fixed = bool(fixed) if fixed is not None or view is None else self.fixed
            if fixed:
                size = fixed
            elif self.fixed:
                return
            else:
                w, h = self.view or (WIDTH, HEIGHT)
                k = max(1, NARROWEST / w)
                size = (round(w * k), round(h * k))
            size = (min(max(size[0], 200), WIDEST), min(max(size[1], 200), HIGHEST))
            if size != self.size:
                self.size = size
                self._size(self.active)
                self._cast()
        self.touch()

    def _show(self, tab):
        with self.film:
            self.active = tab
            self._size(tab)
            self.post("Page.bringToFront", {}, tab)
            self._cast()
        self.touch()

    def _cast(self):
        """Pictures are only made while somebody watches, and only of the tab in front."""
        with self.film:
            want = (self.active, self.size) if self.viewers else None
            if self.casting == want:
                return
            if self.casting and self.casting[0] in self.tabs:
                self.post("Page.stopScreencast", {}, self.casting[0])
            self.casting, self.frame = want, None
            if want:
                self.post("Page.startScreencast", {"width": want[1][0], "height": want[1][1], "quality": 80}, want[0])

    def _film_on(self, tab):
        with contextlib.suppress(Gone):
            self.post("Page.screencastFrameAck", {}, tab)

    # ---------------------------------------------------------------- downloads

    def _watch_download(self, uuid, d):
        """Camoucat doesn't say how far it is, so look at the file."""
        while d["state"] == "running" and self.alive():
            time.sleep(2)
            size = self.box._docker("exec", self.name, "stat", "-c", "%s", "/tmp/downloads/" + uuid, check=False).stdout.strip()
            if d["state"] == "running" and size.isdigit() and int(size) > MOST_DOWNLOAD:
                self._too_large(d)
                with contextlib.suppress(Gone):
                    self.post("Browser.cancelDownload", {"uuid": uuid})

    def _too_large(self, d):
        d.update(state="failed", why="larger than %d MB. Download it with the shell instead" % (MOST_DOWNLOAD >> 20))
        self.touch()

    def _save_download(self, uuid, d):
        try:
            size = self.box._docker("exec", self.name, "stat", "-c", "%s", "/tmp/downloads/" + uuid).stdout.strip()
            if int(size) > MOST_DOWNLOAD:
                return self._too_large(d)
            r = self.box._docker("exec", self.name, "cat", "/tmp/downloads/" + uuid, timeout=120, most=MOST_DOWNLOAD + 100)
            start, dot, end = d["name"].rpartition(".")
            path = self.box._exec(self.where, "/bin/sh", "-c", FREE_NAME, "sh", start if start else end, dot + end if start else "").stdout.decode("utf-8", "replace").strip()
            self.box.write_file(self.where, path, r.stdout)
            d.update(path=path, state="done")
        except SandboxError as e:
            d.update(state="failed", why=str(e))
        finally:
            self.box._docker("exec", self.name, "rm", "-f", "/tmp/downloads/" + uuid, check=False)
        self.touch()

    # ---------------------------------------------------------------- the page. A thing in it is (frame, world, number)

    def world(self, tab, frame=None):
        end = time.time() + 3
        while time.time() < end and not self.closed:
            world = tab.worlds.get(frame or tab.main, {}).get("qubane")
            if world:
                return world
            self.check_stop()
            time.sleep(0.02)
        raise Trouble("The page is being loaded. Try again in a moment.")

    def _result(self, r, wrong, value=True):
        if "exceptionDetails" in r:
            d = r["exceptionDetails"]
            text = d.get("text") or str(d.get("value"))
            raise Trouble("%s: %s" % (wrong, text[:3000]))
        r = r.get("result") or {}
        return r.get("value") if value else r.get("objectId")

    def evaluate(self, tab, code, world=None, value=True, timeout=20):
        r = self.call("Runtime.evaluate", {"executionContextId": world or self.world(tab), "expression": code, "returnByValue": value}, tab, timeout=timeout)
        return self._result(r, "The script failed", value)

    def on(self, tab, thing, code, *args, agent=False, value=True):
        """Call a function in the page with an element."""
        r = self.call("Runtime.callFunction", {"executionContextId": thing[1], "functionDeclaration": "(...a) => (%s)(...a)" % code,
                                               "args": [{"objectId": thing[2]}] + [{"objectId": a[2]} if isinstance(a, tuple) else {"value": a} for a in args], "returnByValue": value}, tab, agent, dialog=True)
        return self._result(r or {}, "That didn't work on this element", value)

    def reacts(self, tab):
        """Raises Stuck when the page hangs."""
        try:
            self.evaluate(tab, "1", timeout=5)
        except Stuck:
            raise
        except Trouble:
            pass  # it's being loaded, for example

    def element(self, tab, ref):
        frame, thing = tab.refs.get(ref) or (None, None), None
        if frame[0]:
            with contextlib.suppress(Trouble):
                thing = self.evaluate(tab, "qubane.get(%d)" % ref, frame[1], value=False)
        if not thing:
            raise Trouble("There is no [%d] on the page now. Look at the page again." % ref)
        return frame[0], frame[1], thing

    def text(self, tab):
        """The whole page as text, and what the first lines about it say. None while it's being loaded."""
        parts, first, refs = [], None, {}
        for frame in list(tab.frames)[:40]:
            world = tab.worlds.get(frame, {}).get("qubane")
            try:
                if not world:
                    if frame != tab.main:
                        continue
                    world = self.world(tab)
                r = self.evaluate(tab, "qubane.look(%d)" % self.next_ref, world)
                self.next_ref = r["next"]
            except Gone:
                raise
            except (Trouble, TypeError) as e:
                if frame == tab.main and isinstance(e, Stuck):
                    raise
                continue  # it is just being replaced
            refs.update(dict.fromkeys(r["refs"], (frame, world)))
            if frame == tab.main:
                first = r
                if tab.title != r["title"]:
                    tab.title = r["title"]
                    self.touch()
                parts.insert(0, r["text"] or "(the page is empty)")
            elif r["text"]:
                parts.append("--- Frame %s\n%s" % (r["url"][:150], r["text"]))
        tab.refs = refs
        if first is None:
            return None
        scrolled = "Scrolled to %d of %d" % (first["y"], first["height"] - first["view"]) if first["height"] > first["view"] + 5 else ""
        return "\n\n".join(parts), [first["title"] or "(no title)", first["url"], scrolled]

    def look(self, tab, start=0, most=12000, find=None):
        if tab.dialog:
            return "The page shows a dialog and waits: %s" % self.dialog_text(tab)
        page = self.text(tab)
        if page is None:
            return "The page is being loaded. Look again in a moment."
        tab.seen = text, head = page
        if find:
            lines, wanted = text.split("\n"), find.lower()
            keep = sorted({k for n, line in enumerate(lines) if wanted in line.lower() for k in range(max(0, n - 2), min(len(lines), n + 3))})
            text = "\n".join(("[...]\n" if n and keep[n - 1] != k - 1 else "") + lines[k] for n, k in enumerate(keep)) or "(%r isn't on the page)" % find
        end = start + most
        more = "\n[The page is longer: this is %d to %d of %d characters. Use look with `from` or `find` for the rest.]" % (start, end, len(text)) if len(text) > end else ""
        return "\n".join(filter(None, head)) + "\n\n" + text[start:end] + more

    def news(self, tab, most=6000):
        """What an action changed. The page itself when the model doesn't know it yet, or when little of it is left."""
        before = tab.seen
        page = before and not tab.dialog and self.text(tab)
        if not page or tab.seen is not before:  # another one took its place meanwhile
            return self.look(tab, most=most)
        changed = difference(before[0], page[0])
        if changed is None or len(changed) > 0.7 * len(page[0]) and len(changed) > 1500:
            return self.look(tab, most=most)
        tab.seen = page
        said = [a for a, b in zip(page[1], before[1]) if a and a != b]
        if len(changed) > SHORT:
            changed = changed[:SHORT] + "\n[%d more characters of changes. Use look for the whole page.]" % (len(changed) - SHORT)
        return "\n".join(said + ["Changed on the page (+ new, - gone):\n" + changed if changed else "Nothing else changed in the page's text." if said else "Nothing changed in the page's text."])

    @staticmethod
    def dialog_text(tab):
        return "%s \"%s\"" % ({"confirm": "OK or Cancel?", "prompt": "a text is asked:", "alert": "a message:"}.get(tab.dialog["kind"], ""), tab.dialog["text"])

    def answer(self, tab, ok, text="", agent=False):
        params = {"dialogId": tab.dialog["id"], "accept": ok}
        self.call("Page.handleDialog", dict(params, promptText=text) if ok and tab.dialog["kind"] == "prompt" else params, tab, agent)

    def open(self, tab, url, agent=False):
        """Go to an address. Gives what went wrong, or None. A download isn't wrong, though the page stays as it was."""
        before, look = set(self.downloads), time.time() + 10
        n = self.call("Page.navigate", {"frameId": tab.main, "url": url}, tab, agent, timeout=60).get("navigationId")
        end = time.time() + 60
        while n and n not in tab.ended:
            if time.time() > end:
                return "it doesn't answer"
            if self.closed or tab not in self.tabs:
                raise Gone
            if agent and self.human:
                raise Taken
            if set(self.downloads) - before:
                return None
            self.check_stop()
            if agent and look and time.time() > look:  # is it slow, or does the page that is there now hang? That one never goes away
                look = None
                self.reacts(tab)
            time.sleep(0.02)
        wrong = tab.ended.get(n)
        if wrong:
            time.sleep(0.2)
        return None if set(self.downloads) - before else wrong

    def settle(self, tab, cancel=None, longest=15):
        """Wait until the page is quiet after something was done."""
        began = time.time()
        time.sleep(0.2)
        while time.time() < began + longest and not self.closed and not (cancel is not None and cancel.is_set()):
            tab = self.active
            now = time.time()
            waiting = [t for t in list(tab.requests.values()) if now - t < 5]
            saving = any(d["state"] == "saving" for d in list(self.downloads.values()))
            if tab.dialog or tab.chooser or not tab.loading and not saving and (not waiting or now > began + 3):
                break
            time.sleep(0.05)
        time.sleep(0.1)

    # ---------------------------------------------------------------- mouse and keys

    @staticmethod
    def _mods(mods):
        """Which modifier keys are down, the way Camoucat counts them."""
        return (mods & 3) | (8 if mods & 4 else 0) | (4 if mods & 8 else 0)

    def _mouse(self, kind, x, y, button="left", held=0, mods=0, times=1):
        return "Page.dispatchMouseEvent", {"type": kind, "x": x, "y": y, "button": BUTTONS[button][0] if kind != "mousemove" else 0, "buttons": held, "clickCount": times if kind != "mousemove" else 0, "modifiers": self._mods(mods)}

    def click_at(self, tab, x, y, button="left", times=1):
        self.call(*self._mouse("mousemove", x, y), tab, True, dialog=True)
        for n in range(1, times + 1):
            self.pressed = (tab, x, y, button)
            self.post(*self._mouse("mousedown", x, y, button, BUTTONS[button][1], times=n), tab, True)
            try:
                self.call(*self._mouse("mouseup", x, y, button, times=n), tab, True, timeout=10, dialog=True)
            except Trouble:
                pass  # the page may be gone by then
            finally:
                self.pressed = None

    def wheel(self, tab, x, y, dx, dy, mods=0, agent=False):
        self.call("Page.dispatchWheelEvent", {"x": x, "y": y, "deltaX": dx, "deltaY": dy, "deltaZ": 0, "modifiers": self._mods(mods)}, tab, agent, dialog=True)

    @staticmethod
    def _values(kind, key, code, number, again=False):
        return {"type": kind, "key": key, "code": code, "keyCode": number, "location": 2 if code.endswith("Right") and len(key) > 1 and "Arrow" not in code else 1 if code.endswith("Left") and "Arrow" not in code else 3 if code.startswith("Numpad") else 0, "repeat": again}

    def _key(self, tab, kind, key, code, number, text="", again=False, agent=False, wait=True):
        values = self._values(kind, key, code, number, again)
        if text and kind == "keydown":
            values["text"] = text
        if not wait:
            return self.post("Page.dispatchKeyEvent", values, tab, agent)
        with contextlib.suppress(Trouble, Stopped):  # a key that opens another page never gets its answer. And after a stop it still has to come up again
            self.call("Page.dispatchKeyEvent", values, tab, agent, timeout=10, dialog=True)

    def hold(self, tab, mods, agent=False, wait=True):
        """Press or let go of Alt, Control, Meta and Shift, until just these are down."""
        for bit, key, code, number in HOLD:
            if (tab.held ^ mods) & bit:
                self._key(tab, "keydown" if mods & bit else "keyup", key, code, number, agent=agent, wait=wait)
                tab.held ^= bit

    def key(self, tab, combination, agent=True):
        *mods, name = combination.split("+") if combination != "+" and not combination.endswith("++") else combination[:-1].split("+")[:-1] + ["+"]
        if any(m.strip().lower() not in MODS for m in mods):
            raise Trouble("I don't know the key %s. Examples: Enter, Escape, ArrowDown, Control+A." % combination)
        held = sum({MODS[m.strip().lower()] for m in mods})
        name = {"esc": "Escape", "return": "Enter", "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight", " ": "Space", "del": "Delete"}.get(name.lower(), name)
        known = next((k for k in KEYS if k.lower() == name.lower()), None)
        if not known and len(name) != 1:
            raise Trouble("I don't know the key %s. Examples: Enter, Escape, ArrowDown, Control+A." % combination)
        try:
            self.hold(tab, held, agent)
            if known:
                self._press(tab, " " if known == "Space" else known, *KEYS[known], agent=agent)
            else:
                self._press(tab, name.upper() if held & 8 else name.lower() if held else name, *key_of(name), agent=agent)
        finally:
            self.hold(tab, 0)

    def _press(self, tab, key, code, number, agent):
        self._key(tab, "keydown", key, code, number, agent=agent)
        self._key(tab, "keyup", key, code, number)  # also when you took control just now, or it would stay down and repeat

    def let_go(self):
        """No key or button is down after this. Camoucat repeats a key that stays down, for ever. Without waiting, because the page may hang."""
        down, self.down = self.down, {}
        with contextlib.suppress(Trouble):
            for tab, message in down.values():
                self.post(*message, tab)
            for tab in list(self.tabs):
                self.hold(tab, 0, wait=False)

    def write(self, tab, text, agent=False):
        """Put text in the field that is in use. Without one, for example in a game, the page gets the keys."""
        self.hold(tab, 0, agent)
        if len(text) <= 300 and "\n" not in text and self.evaluate(tab, "document.activeElement === document.body || !document.activeElement"):
            for c in text:
                self.check_stop()
                self._press(tab, c, *key_of(c), agent=agent)
        else:
            self.call("Page.insertText", {"text": text}, tab, agent, timeout=60, dialog=True)

    def place(self, tab, thing, agent=False):
        """Where to click an element: the middle of the part of it that can be seen."""
        what = {"frameId": thing[0], "objectId": thing[2]}
        with contextlib.suppress(Trouble):
            self.call("Page.scrollIntoViewIfNeeded", what, tab, agent)
        try:
            quads = self.call("Page.getContentQuads", what, tab)["quads"]
        except Trouble:
            quads = []
        for q in quads:
            xs, ys = [min(max(q[p]["x"], 0), self.size[0] - 1) for p in q], [min(max(q[p]["y"], 0), self.size[1] - 1) for p in q]
            if max(xs) - min(xs) >= 1 and max(ys) - min(ys) >= 1:
                return (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
        return None

    def files(self, tab, names, thing=None, agent=False):
        """Give the page files that are in the browser's container already."""
        thing = thing or tab.chooser["thing"]
        self.call("Page.setFileInputFiles", {"frameId": thing[0], "objectId": thing[2], "files": names}, tab, agent)
        tab.chooser = None
        self.touch()
        threading.Thread(target=self._title_later, daemon=True).start()

    def bring(self, name, data):
        """Put a file into the browser's container, for an upload."""
        name = re.sub(r"[^\w .()-]", "_", posixpath.basename(name))[-120:].strip(" .") or "file"
        folder = "/tmp/uploads/%d" % next(self.numbers)
        self.box._docker("exec", "-i", self.name, "/bin/sh", "-c", 'mkdir -p "$1" && cat > "$1/$2"', "sh", folder, name, stdin=data)
        return folder + "/" + name

    # ---------------------------------------------------------------- who has control

    def take(self):
        with self.writing:  # after this, nothing from the model can get through
            self.human = True
            self.back.clear()
            left, self.pressed = self.pressed, None
        if left:
            self.post(*self._mouse("mouseup", *left[1:]), left[0])
        self.touch()

    def release(self):
        free = self.hands.acquire(timeout=3)  # what you did last comes first, unless the page hangs
        try:
            self.let_go()
            for tab in list(self.tabs):
                tab.seen = None  # you may have changed anything
            with self.writing:
                self.human = False
                self.back.set()
        finally:
            if free:
                self.hands.release()
        self.touch()

    # ---------------------------------------------------------------- for the page

    def state(self):
        t = self.active
        return {"human": self.human, "blocked": self.blocked, "closed": self.closed, "width": self.size[0], "height": self.size[1], "fixed": self.fixed, "url": t.url if t.url != "about:blank" else "",
                "tabs": [{"id": x.target, "title": x.title or x.url, "on": x is t} for x in list(self.tabs)], "scripted": t.scripted, "dialog": t.dialog and {k: t.dialog[k] for k in ("kind", "text", "value")}, "chooser": t.chooser and {"many": t.chooser["many"]},
                "downloads": [dict(d) for d in list(self.downloads.values())[-3:]]}

    def watch(self):
        """Gives everything the live view needs, until the browser is closed or the watcher goes."""
        with self.writing:
            self.viewers += 1
        try:
            self._cast()
            said, shown = None, 0
            while True:
                with self.changed:
                    if self.version == said and (not self.frame or self.frame["n"] == shown):
                        self.changed.wait(10)
                    version, frame = self.version, self.frame
                if version != said:
                    said = version
                    yield {"type": "state", "state": self.state()}
                    if self.closed:
                        return
                elif not frame or frame["n"] == shown:
                    yield {"type": "alive"}
                if frame and frame["n"] != shown:
                    shown = frame["n"]
                    yield {"type": "frame", "data": frame["data"]}
                    if ack := frame.pop("ack", None):  # the next one only comes when this one has arrived
                        self._film_on(ack)
        finally:
            with self.writing:
                self.viewers -= 1
            if self.human and not self.viewers:  # you closed the page, perhaps with a key down
                self.let_go()
            with contextlib.suppress(Trouble):
                self._cast()

    def do(self, events):
        """What the user does in the live view. Only while the user has control."""
        with self.hands:
            fine = not self.human  # then nothing is done, so nothing of the model's is let go
            try:
                answer = self._do(events)
                fine = self.human
                return answer
            finally:
                if not fine:  # the rest doesn't come any more, so no key would be let go
                    self.let_go()

    def _do(self, events):
        answer = {}
        for e in events:
            if not self.human:
                raise Trouble("Take control first.")
            t, kind = self.active, e["t"]
            if kind in ("move", "down", "up", "wheel"):
                x, y, mods, held, button = float(e["x"]), float(e["y"]), int(e.get("m", 0)), int(e.get("held", 0)), e.get("b", "left")
                if kind == "down" and button == "left" and not t.dialog:
                    choice = self._select_at(t, x, y)
                    if choice:
                        answer["choose"] = dict(choice, x=x, y=y)
                        continue
                if kind == "wheel":
                    self.wheel(t, x, y, float(e["dx"]), float(e["dy"]), mods)
                elif kind == "move":
                    self.post(*self._mouse("mousemove", x, y, button, held, mods), t)
                else:  # what you type next is for the field you clicked
                    if kind == "down":
                        self.down["mouse"] = t, self._mouse("mouseup", x, y, button)
                    else:
                        t = self.down.pop("mouse", (t,))[0]
                    with contextlib.suppress(Trouble):
                        self.call(*self._mouse("mousedown" if kind == "down" else "mouseup", x, y, button, held, mods, int(e.get("n", 1))), t, timeout=5, dialog=True)
            elif kind == "key" and e.get("key") == " " and not e.get("up") and (choice := self._select_in_use(t)):
                answer["choose"] = choice
            elif kind == "key":
                key, up = str(e["key"]), bool(e.get("up"))
                bit = next((b for b, k, _, _ in HOLD if k == key), 0)
                if bit:
                    self.hold(t, t.held & ~bit if up else t.held | bit)
                    continue
                self.hold(t, int(e.get("m", 0)))
                text = str(e.get("text", ""))
                code, number = str(e.get("code", "")), int(e.get("v", 0))
                if up:
                    t = self.down.pop(code or key, (t,))[0]  # where it went down, also when that opened another tab
                else:
                    self.down[code or key] = t, ("Page.dispatchKeyEvent", self._values("keyup", key, code, number))
                self._key(t, "keyup" if up else "keydown", key, code, number, text if len(text) == 1 and text >= " " else "", bool(e.get("again")))
            elif kind == "free":  # the view isn't in use any more, so no key is down
                self.let_go()
            elif kind == "text":
                self.write(t, str(e["text"]))
            elif kind == "copy":
                self.hold(t, 0)
                for frame in list(t.frames):
                    with contextlib.suppress(Trouble):
                        answer["copied"] = answer.get("copied") or self.evaluate(t, "qubane.copied()", self.world(t, frame))
                if e.get("cut") and answer.get("copied"):
                    self.key(t, "Delete", agent=False)
            elif kind == "choose":
                self.on(t, self._thing_at(t, float(e["x"]), float(e["y"])), "(e, n) => qubane.choose(e.closest('select'), n)", int(e["n"]))
            elif kind == "open":
                wrong = self.open(t, address(e["url"]))
                if wrong:
                    raise Trouble("That page could not be opened: %s." % plain(wrong))
            elif kind in ("back", "forward"):
                self.go(t, -1 if kind == "back" else 1)
            elif kind == "reload":
                self.post("Page.reload", {}, t)
            elif kind == "tab":
                self.switch(e["id"])
            elif kind == "new":
                self.call("Browser.newPage")
            elif kind == "close":
                gone = next((x for x in self.tabs if x.target == e["id"]), None)
                if gone:
                    self.post("Page.close", {}, gone)
            elif kind == "dialog" and t.dialog:
                self.answer(t, bool(e["ok"]), str(e.get("text", "")))
            elif kind == "no-files" and t.chooser:
                t.chooser = None
                self.touch()
        if any(e["t"] in ("up", "key", "dialog", "choose") for e in events) and not (self.asking and self.asking.is_alive()):
            self.asking = threading.Thread(target=self._title_later, daemon=True)  # a page that changes its title doesn't say so
            self.asking.start()
        return answer

    def _title_later(self):
        time.sleep(0.4)
        with contextlib.suppress(Trouble):
            self._ask_title(self.active)

    def _thing_at(self, tab, x, y):
        """What is at this place, also when that's inside a frame."""
        frame = tab.main
        for _ in range(6):
            world = self.world(tab, frame)
            thing = self.evaluate(tab, "qubane.at(%f, %f)" % (x, y), world, value=False, timeout=3)
            if not thing:
                raise Trouble("There is nothing.")
            thing = (frame, world, thing)
            corner = self.on(tab, thing, "(e) => qubane.corner(e)")
            if not corner:
                return thing
            frame = self.call("Page.describeNode", {"frameId": frame, "objectId": thing[2]}, tab).get("contentFrameId")
            if not frame:
                return thing
            x, y = x - corner[0], y - corner[1]
        return thing

    def _select_in_use(self, tab):
        with contextlib.suppress(Trouble):
            at = self.evaluate(tab, "(() => { const e = document.activeElement; if (e?.tagName !== 'SELECT') return null; const r = e.getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2]; })()", timeout=3)
            choice = at and self._select_at(tab, *at)
            return choice and dict(choice, x=at[0], y=at[1])
        return None

    def _select_at(self, tab, x, y):
        """The list of a drop-down is a window of the system, so it isn't in the pictures. The page shows its own."""
        with contextlib.suppress(Trouble):
            return self.on(tab, self._thing_at(tab, x, y), "(e) => qubane.list(e)")
        return None

    def go(self, tab, step, agent=False):
        if not self.call("Page.goBack" if step < 0 else "Page.goForward", {"frameId": tab.main}, tab, agent).get("success"):
            raise Trouble("There is no page to go %s to." % ("back" if step < 0 else "forward"))

    def switch(self, target):
        tab = next((t for t in self.tabs if t.target == target), None)
        if not tab:
            raise Trouble("That tab isn't there any more.")
        self._show(tab)

    def script(self, tab, code):
        """Run the model's JavaScript in the page's own world, and give the value of its last line as JSON, or None."""
        world = tab.worlds.get(tab.main, {}).get("")
        if not world:
            raise Trouble("The page is being loaded. Try again in a moment.")

        def fits(body):  # only reads it: nothing runs
            try:
                self.evaluate(tab, "(async () => {%s\n}, 0)" % body)
                return True
            except (Gone, Stuck):
                raise
            except Trouble as e:
                self.wrong = str(e)
                return False
        cuts = [m.end() for m in re.finditer(r"[;\n]", code.rstrip().rstrip(";"))][-60:]
        ways = ["return (%s\n)" % code.strip().rstrip(";")] + ["%s\nreturn (%s\n)" % (code[:n], code[n:].strip().rstrip(";")) for n in reversed(cuts) if code[n:].strip()] + [code]
        body = next((w for w in ways if fits(w)), None)
        if body is None:
            raise Trouble(self.wrong)
        whole = "(async () => { const v = await (async () => {%s\n})(); let t; try { t = JSON.stringify(v, null, 1); } catch {} return v === undefined ? '' : typeof v === 'string' ? 's' + v : 'j' + (t ?? String(v)); })()" % body
        params = {"executionContextId": world, "functionDeclaration": "(utilityScript, ...args) => utilityScript.evaluate(...args)", "returnByValue": True,
                  "args": [{"value": None}, {"value": False}, {"value": True}, {"value": "mw:" + whole}, {"value": 0}]}
        try:
            r = self.call("Runtime.callFunction", params, tab, True, timeout=30, dialog=True)
        except Stuck:
            self.reacts(tab)
            raise Trouble("The script didn't end within 30 seconds. It may still be waiting for something, but the page reacts.")
        return "" if r is None else self._result(r, "The script failed")

    def console_text(self, tab):
        out = []
        for kind, args, world in list(tab.console):
            words = []
            for a in args:
                if "value" in a or not a.get("objectId"):
                    words.append(str(a.get("value", a.get("unserializableValue", a.get("type", "undefined")))))
                    continue
                try:
                    words.append(str(self._result(self.call("Runtime.callFunction", {"executionContextId": world, "functionDeclaration": "(o) => { try { return o instanceof Error || o?.stack ? String(o) : o?.outerHTML?.slice(0, 300) ?? JSON.stringify(o) ?? String(o); } catch { return String(o); } }",
                                                                                     "args": [{"objectId": a["objectId"]}], "returnByValue": True}, tab, timeout=3), "?")))
                except Gone:
                    raise
                except Trouble:
                    words.append("(%s)" % (a.get("subtype") or a.get("type") or "object"))
            out.append("%s: %s" % (kind, " ".join(words)[:2000]))
        return "\n".join(out)


def time_zone():
    """The PC's, so that pages show the time you have. WSL takes it over from Windows."""
    with contextlib.suppress(OSError):
        where = os.path.realpath("/etc/localtime")
        if "/zoneinfo/" in where:
            return where.split("/zoneinfo/")[1]
    return "UTC"


def key_of(c):
    """The key for a character: its name and its number."""
    if c.isascii() and c.isalpha():
        return "Key" + c.upper(), ord(c.upper())
    if c.isascii() and c.isdigit():
        return "Digit" + c, ord(c)
    return ("Space", 32) if c == " " else ("", 0)


def plain(error):
    """What went wrong with a page, in words."""
    known = {"CONNECTION_REFUSED": "nothing answers there", "UNKNOWN_HOST": "there is no such address", "NET_TIMEOUT": "it doesn't answer", "NET_RESET": "the connection was broken off", "PROXY_CONNECTION_REFUSED": "nothing answers there",
             "BINDING_ABORTED": "it was broken off", "OFFLINE": "there is no internet connection"}
    return next((text for name, text in known.items() if name in str(error)), str(error)[:200])


def difference(old, new):
    """The lines that differ between two texts of a page, each with a sign in front: "" when there are none. None when it takes too long to say."""
    if old == new:
        return ""
    bare = lambda text: [re.sub(r" \(focus\)(?=\])", "", line) for line in text.split("\n") if line.strip()]
    a, b = bare(old), bare(new)
    while a and b and a[0] == b[0]:
        cut = next((n for n, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
        a, b = a[cut:], b[cut:]
    while a and b and a[-1] == b[-1]:
        a.pop(), b.pop()
    if len(a) * len(b) > 4_000_000:
        return None
    out, gone = [], 0
    for kind, a1, a2, b1, b2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if kind == "equal":
            continue
        for n, line in enumerate(b[b1:b2]):
            was = a[a1 + n] if a1 + n < a2 else ""
            out.append("+ " + (line if len(line) < 250 or not was else around(was, line)))
        left = a[a1 + (b2 - b1):a2]  # a line that was only changed is shown as it is now
        gone += max(0, len(left) - 5)
        out += ["- " + (line if len(line) < 100 else line[:100] + "...") for line in left[:5]]
    return "\n".join(out + (["- and %d more lines are gone" % gone] if gone else []))


def around(was, now):
    """The part of a long line that changed, with a little of what is around it."""
    start = next((n for n, (x, y) in enumerate(zip(was, now)) if x != y), min(len(was), len(now)))
    end = next((n for n, (x, y) in enumerate(zip(was[start:][::-1], now[start:][::-1])) if x != y), min(len(was), len(now)) - start)
    first, last = max(0, start - 80), min(len(now), len(now) - end + 80)
    return ("..." if first else "") + now[first:last] + ("..." if last < len(now) else "")


def address(url):
    url = str(url).strip()
    if not re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:(?!\d)", url):
        url = ("http://" if re.match(r"(localhost|127\.|\[|\d+\.\d+\.\d+\.\d+)|[^/]*:\d", url) else "https://") + url
    if not re.match(r"(https?://[^/]|about:blank$|data:)", url):
        raise Trouble("Only http and https addresses can be opened.")
    return url


class Browsers:
    """The browsers of all chats, and what the model does with them."""

    def __init__(self, box):
        self.box, self.lock, self.running, self.locks = box, threading.Lock(), {}, {}
        box.browsers = self
        self.on_change = lambda cid: None  # set by the engine: the page has a button that depends on whether there is a browser

    def clean(self):
        """Leftovers of a Qubane that crashed."""
        r = self.box._docker("ps", "-aq", "--filter", "label=qubane.browser", check=False)
        for name in r.stdout.decode().split():
            self.box._docker("rm", "-f", name, check=False)

    def get(self, cid):
        b = self.running.get(cid)
        return b if b and b.alive() else None

    def start(self, cid, where):
        """The browser of a chat, started if needed. where: whose container's network it uses."""
        with self.lock:
            lock = self.locks.setdefault(cid, threading.Lock())
        with lock:
            self.box.start(where)
            b = self.running.get(cid)
            if b and b.alive() and b.net == b.instance():
                return b
            if b:
                b.close()
            self.running[cid] = b = Browser(self.box, cid, where, self.box.browser_memory())
        self.on_change(cid)
        return b

    def close(self, cid, where=False):
        """where: close all browsers that use this chat's network, because its container is about to stop."""
        with self.lock:
            gone = [self.running.pop(k) for k, b in list(self.running.items()) if (b.where if where else k) == cid]
        for b in gone:
            b.close()
            self.on_change(b.cid)

    def forget(self, cid):
        """The model no longer has what it saw of the pages, after a summary for example. So it gets whole pages again."""
        b = self.get(cid)
        for tab in list(b.tabs) if b else ():
            tab.seen = tab.pictured = None

    def info(self, cid):
        b = self.get(cid)
        return {"human": b.human, "blocked": b.blocked} if b else None

    def in_use(self, cid):
        """Somebody watches or controls a browser that needs this container."""
        return any(b.where == cid and b.alive() and (b.human or b.viewers) for b in list(self.running.values()))

    # ---------------------------------------------------------------- what the model does

    def act(self, cid, where, given, cancel):
        """One action of the model. Returns (content, extra)."""
        with self.box.using(where):
            b = self.start(cid, where)
            b.own.cancel, began = cancel, b.sent
            try:
                return self._act_or_wait(b, given, cancel)
            except Stopped:
                raise Trouble("Stopped before it was done%s." % (", so it may be partly done" if b.sent > began else ""))
            finally:
                b.own.cancel = None

    def _act_or_wait(self, b, given, cancel):
        if b.human:
            return self._wait(b, cancel)
        began = b.sent
        b.messages.clear()
        before = set(b.downloads)
        try:
            tab = b.active
            content, extra = self._act(b, tab, given, cancel)
        except Taken:
            with contextlib.suppress(Trouble):
                b.hold(b.active, 0)  # a key combination may have been cut off
            return self._wait(b, cancel, "part" if b.sent > began else "no")
        notes = list(b.messages)
        for guid, d in list(b.downloads.items()):
            if guid not in before or d.get("told") != d["state"]:
                d["told"] = d["state"]
                notes.append({"running": "Downloading %s." % d["name"], "saving": "Downloading %s." % d["name"], "done": "Downloaded: %s" % d.get("path"), "failed": "The download of %s failed: %s." % (d["name"], d.get("why"))}[d["state"]])
        if b.active.chooser:
            notes.append("The page asks for a file. Use upload with a path, without ref.")
        if b.human:  # taken at the very end: what the page shows now is the user's business
            return self._wait(b, cancel, "yes")
        note = "".join("\n[%s]" % n for n in notes)
        content = content + note if isinstance(content, str) else content + ([{"type": "text", "text": note.strip()}] if note else [])
        return content, dict(extra, url=b.active.url, title=b.active.title)

    def _wait(self, b, cancel, done="no"):
        """The user has control. What of the model's action isn't done yet is not done later either: the page will be a
        different one. The model has to know exactly, or it might buy or send something twice."""
        said = {"no": "Your action was not done", "part": "Your action was cut off in the middle, so it may be partly done", "yes": "Your action was done before that"}[done]
        end = time.time() + LONGEST_WAIT
        b.blocked = True
        b.touch()
        self.on_change(b.cid)
        try:
            while not b.back.wait(0.2):
                if cancel is not None and cancel.is_set():
                    raise Trouble("The user has taken control of the browser. %s." % said)
                if not b.alive():
                    raise Gone
                if time.time() > end:
                    return "The user has taken control of the browser; wait. %s. Call browser with the action wait to go on waiting, or do something else first." % said, {"held": True}
        finally:
            b.blocked = False
            b.touch()
            self.on_change(b.cid)
        if not b.alive():
            raise Gone
        b.settle(b.active, cancel)
        return "The user had taken control of the browser, and has given it back now. %s. The page may be different now:\n\n" % said + b.look(b.active, most=8000), {"held": True}

    def _act(self, b, tab, given, cancel):
        what, ref = given["action"], given.get("ref")
        text = given.get("text")

        def need(*names):
            for name in names:
                if given.get(name) is None:
                    raise Trouble("The action %s needs `%s`." % (what, name))

        def after(said=""):
            b.settle(tab, cancel)
            new = "[This is a new tab.]\n" if b.active is not tab and what in ("click", "press", "type") else ""
            return (said + "\n" if said else "") + new + b.news(b.active), {}

        if tab.dialog and what not in ("dialog", "screenshot", "tabs", "switch"):
            raise Trouble("The page waits for an answer to its dialog: %s Use the action dialog, with text \"ok\" or \"cancel\", or the text it asks for." % b.dialog_text(tab))
        if what == "open":
            need("url")
            wrong = b.open(tab, address(given["url"]), True)
            tab.seen = None
            if wrong:
                raise Trouble("The page could not be opened: %s. Web apps in the container are at localhost, and the user's home network can't be reached." % plain(wrong))
            return after()
        if what == "look":
            return b.look(tab, given.get("from", 0), 20000, given.get("find")), {}
        if what == "screenshot":
            size, (x, y) = b.size, (0, 0) if tab.dialog else b.evaluate(tab, "[scrollX, scrollY]")
            data = b.call("Page.screenshot", {"mimeType": "image/jpeg", "quality": 80, "clip": {"x": x, "y": y, "width": size[0], "height": size[1]}}, tab)["data"]
            tab.pictured = size
            return [{"type": "text", "text": "%s\n%s (%d x %d)" % (tab.title, tab.url, *size)}, {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}}], {"image": "data:image/jpeg;base64," + data}
        if what in ("click", "hover"):
            button, times = given.get("button", "left"), 2 if given.get("double") else 1
            if ref is None:
                need("x", "y")
                x, y = given["x"], given["y"]
                if tab.pictured and tab.pictured != b.size:
                    raise Trouble("The browser has another size since your last screenshot, %d x %d now, because the user changed the size of its panel. Things are in other places, so take a new screenshot." % b.size)
            else:
                thing = b.element(tab, ref)
                if what == "click" and b.on(tab, thing, "(e) => e.tagName === 'SELECT' && !e.multiple && e.size < 2"):
                    raise Trouble("[%d] is a list. Choose with the action select." % ref)
                target = (thing[0], thing[1], b.on(tab, thing, "(e) => qubane.target(e)", value=False))
                at = b.place(tab, target, True)
                if at is None:
                    raise Trouble("[%d] can't be seen on the page, so it can't be clicked. Something may have to be opened or closed first." % ref)
                over = b.on(tab, thing, "(e, t) => qubane.covered(e, t)", target)
                if over:
                    raise Trouble("[%d] is covered by %s. Close that first, or click at x=%d, y=%d to click there anyway." % (ref, over, *at))
                x, y = at
            if what == "hover":
                b.call(*b._mouse("mousemove", x, y), tab, True, dialog=True)
            else:
                b.click_at(tab, x, y, button, times)
            return after()
        if what == "type":
            need("text")
            kind = None
            if ref is not None:
                thing = b.element(tab, ref)
                kind = b.on(tab, thing, "(e) => e.tagName === 'INPUT' ? e.type : e.tagName")
                if kind == "SELECT":
                    raise Trouble("This is a list. Use select.")
                if kind in ("date", "time", "month", "week", "datetime-local", "color", "range"):
                    if b.on(tab, thing, "(e, v) => qubane.set(e, v)", text, agent=True) != text and text:
                        raise Trouble("The field doesn't take this. A %s field needs a form such as %s." % (kind, {"date": "2026-01-31", "time": "14:30", "month": "2026-01", "week": "2026-W05", "datetime-local": "2026-01-31T14:30", "color": "#ff0000"}.get(kind, "50")))
                    return after()
                with contextlib.suppress(Trouble):
                    b.call("Page.scrollIntoViewIfNeeded", {"frameId": thing[0], "objectId": thing[2]}, tab, True)
                b.on(tab, thing, "(e, r) => qubane.ready(e, r)", not given.get("add"), agent=True)
            if text:
                b.write(tab, text, agent=True)
            elif not given.get("add"):
                b.key(tab, "Delete")
            if given.get("submit"):
                b.key(tab, "Enter")
            return after()
        if what == "press":
            need("key")
            b.key(tab, given["key"])
            return after()
        if what == "select":
            need("ref", "text")
            thing = b.element(tab, ref)
            if b.on(tab, thing, "(e) => e.tagName") != "SELECT":
                raise Trouble("[%d] isn't a list. Click it, and then click the choice." % ref)
            done = b.on(tab, thing, "(e, v) => qubane.choose(e, v)", text, agent=True)
            if done is None:
                raise Trouble("There is no choice %r in this list." % text)
            return after("Chosen: %s" % done)
        if what == "scroll":
            way = given.get("direction", "down")
            if ref is not None and "direction" not in given:
                b.place(tab, b.element(tab, ref), True)
            else:
                at = b.place(tab, b.element(tab, ref), True) if ref is not None else None
                x, y = at or (b.size[0] / 2, b.size[1] / 2)
                b.wheel(tab, x, y, {"left": -600, "right": 600}.get(way, 0), {"up": -0.8, "down": 0.8}.get(way, 0) * b.size[1], agent=True)
                time.sleep(0.3)  # it scrolls smoothly
            return after()
        if what in ("back", "forward", "reload"):
            b.post("Page.reload", {}, tab, agent=True) if what == "reload" else b.go(tab, -1 if what == "back" else 1, True)
            return after()
        if what == "wait":
            end = time.time() + min(120, given.get("seconds", 30 if text else 2))
            while time.time() < end and not cancel.is_set() and not b.human:
                if text and not tab.dialog and text.lower() in "\n".join((b.text(tab) or ("",))[:1]).lower():
                    return after("%r is there." % text)
                time.sleep(0.4)
            return after("%r didn't appear." % text if text else "")
        if what == "script":
            need("text")
            tab.scripted = True
            value = b.script(tab, text)
            b.settle(tab, cancel, longest=5)
            out = (value[1:] or "(empty text)") if value else "(nothing)"
            return out if len(out) < 30000 else out[:30000] + "\n[cut off]", {}
        if what == "console":
            return b.console_text(tab)[-20000:] or "(nothing)", {}
        if what == "dialog":
            if not tab.dialog:
                raise Trouble("There is no dialog.")
            answer = text or "ok"
            b.answer(tab, answer.lower() != "cancel", answer, agent=True)
            return after()
        if what == "upload":
            need("path")
            thing = b.element(tab, ref) if ref is not None else None
            if thing is None and not tab.chooser:
                raise Trouble("Give the ref of a file field, or click the button that asks for a file first.")
            path = given["path"] if given["path"].startswith("/") else "/workspace/" + given["path"]
            name = b.bring(path, self.box.read_file(b.where, path, most_mb=MOST_DOWNLOAD >> 20))
            b.files(tab, [name], thing, True)
            return after("Given: %s" % path)
        if what == "resize":
            if given.get("width") or given.get("height"):
                need("width", "height")
            if b.human:
                raise Taken
            b.fit(fixed=(given["width"], given["height"]) if given.get("width") else None)
            return after("It is %d x %d now." % b.size)
        if what in ("tabs", "switch", "close"):
            tabs = list(b.tabs)
            if what != "tabs":
                n = given.get("tab")
                if n is None and what == "close":
                    n = tabs.index(tab) + 1
                if n is None or not 1 <= n <= len(tabs):
                    raise Trouble("Give the number of a tab, from 1 to %d." % len(tabs))
                if what == "switch":
                    if b.human:
                        raise Taken
                    b.switch(tabs[n - 1].target)
                    b.active.seen = None
                    return after()
                b.post("Page.close", {}, tabs[n - 1], agent=True)
                time.sleep(0.2)
                b.settle(tab, cancel)
            return "\n".join("%d. %s%s, %s" % (n, "(in front) " if t is b.active else "", t.title or "(no title)", t.url) for n, t in enumerate(list(b.tabs), 1)), {}
        raise Trouble("There is no action %s." % what)


ACTIONS = ["open", "look", "click", "type", "press", "select", "scroll", "screenshot", "hover", "back", "forward", "reload", "wait", "script", "console", "dialog", "upload", "resize", "tabs", "switch", "close"]
