"""What Qubane does outside its page: it says when a chat is done or needs you, it can start together with the PC, and it talks
with the program that shows its icon next to the clock. On Windows that one is tray.ps1, on Linux tray.py.

That program starts Qubane with "qubane web --tray" and talks with it through its input and output, a line at a time. Qubane says
JSON in plain ASCII, such as {"type": "ready", "address": "http://..."}. It hears words: "quit", and "autostart on" or "autostart
off" as an answer. When its input ends, that program is gone, and Qubane ends as well."""

import base64
import contextlib
import html
import json
import logging
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time

from . import windows

log = logging.getLogger("qubane")
COMMAND = "/usr/local/bin/qubane"
ICON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "icon")
SAYS = {"asks": "Needs your answer", "error": "Stopped with an error", "done": "Done"}  # the most urgent first
GATHER, GAP = 2, 10  # seconds that it waits for others, so that they come as one, and the least between two notices
ENTRY = """[Desktop Entry]
Type=Application
Name=Qubane
Icon=%s.svg
Exec=%s tray --anyway --quiet
Terminal=false
"""
# For Windows without the icon. The texts come in the environment, so nothing in them can be run.
TELL = """
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
$icon = New-Object Windows.Forms.NotifyIcon
try { $icon.Icon = New-Object Drawing.Icon $env:QUBANE_ICON } catch { $icon.Icon = [Drawing.SystemIcons]::Information }
$icon.Text = 'Qubane'; $icon.Visible = $true
$icon.add_BalloonTipClicked({ if ($env:QUBANE_PAGE) { Start-Process $env:QUBANE_PAGE }; [Windows.Forms.Application]::Exit() })
$icon.add_BalloonTipClosed({ [Windows.Forms.Application]::Exit() })
$end = New-Object Windows.Forms.Timer; $end.Interval = 30000; $end.add_Tick({ [Windows.Forms.Application]::Exit() }); $end.Start()
$icon.ShowBalloonTip(10000, $env:QUBANE_TITLE, $env:QUBANE_TEXT, 'None')
[Windows.Forms.Application]::Run()
$icon.Dispose()
"""
tray = None  # the program with the icon, when it started this one


class Tray:
    """The other side of that program."""

    def __init__(self):
        self.saying, self.asking, self.answers = threading.RLock(), threading.Lock(), queue.Queue()  # the first is an RLock because a signal can come while the main thread has it
        self.input, self.output = os.dup(0), os.dup(1)
        nothing = os.open(os.devnull, os.O_RDONLY)  # programs that Qubane starts must not read or write here
        os.dup2(nothing, 0)
        os.dup2(2, 1)
        os.close(nothing)
        threading.Thread(target=self._hear, daemon=True).start()

    def _hear(self):
        rest = b""
        with contextlib.suppress(OSError):
            while data := os.read(self.input, 4096):
                *lines, rest = (rest + data).split(b"\n")
                for line in lines:
                    words = line.decode("utf-8", "replace").strip("\ufeff\r ").split()  # .NET may begin with that mark
                    if words == ["quit"]:
                        return end()
                    if words[:1] == ["autostart"]:
                        self.answers.put(words[1:] == ["on"])
        end()

    def say(self, **what):
        with self.saying, contextlib.suppress(OSError):  # it's gone, and then its input ends too
            os.write(self.output, json.dumps(what).encode() + b"\n")

    def autostart(self, on=None):
        with self.asking:
            while not self.answers.empty():  # one that came too late
                self.answers.get_nowait()
            self.say(type="autostart", on=on)
            try:
                return self.answers.get(timeout=10)
            except queue.Empty:
                raise ValueError("The icon next to the clock doesn't answer. Try it again in a moment.")


def end():
    os.kill(os.getpid(), signal.SIGTERM)  # the main thread closes everything


def attach():
    global tray
    tray = Tray()


# ---------------------------------------------------------------- starting with the PC

def on_linux():
    """Is this a Linux desktop? One in WSL isn't."""
    return not windows.here() and bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def can_start():
    return bool(tray) if windows.here() else on_linux() and os.path.exists(COMMAND)


def autostart_file():
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "autostart", "qubane.desktop")


def autostart(on=None):
    """Does Qubane start with the PC? on: change it. What counts is only the file that the system looks at."""
    if not can_start():
        raise ValueError("That isn't possible here.")
    if windows.here():
        return tray.autostart(on)
    path = autostart_file()
    if on:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(ENTRY % (ICON, COMMAND))
    elif on is False:
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = [line.strip().replace(" ", "").lower() for line in f]
    except FileNotFoundError:
        return False
    return not {"hidden=true", "x-gnome-autostart-enabled=false"} & set(lines)  # this is how desktops turn it off


# ---------------------------------------------------------------- notices

def tell(title, text, address):
    """A notice of the system itself. Clicking it opens the address. Returns the program that shows it, if there is one."""
    if windows.here():
        return tray.say(type="tell", title=title, text=text, address=address) if tray else tell_windows(title, text, address)
    if shutil.which("notify-send"):
        return tell_linux(title, text, address)
    return None


def tell_windows(title, text, address):
    env = dict(os.environ, QUBANE_TITLE=title, QUBANE_TEXT=text, QUBANE_PAGE=address, QUBANE_ICON=ICON + ".ico", WSLENV="QUBANE_TITLE:QUBANE_TEXT:QUBANE_PAGE:QUBANE_ICON/p")
    for program in windows.PROGRAMS:
        with contextlib.suppress(OSError):
            p = subprocess.Popen([*program, "-NoProfile", "-NonInteractive", "-EncodedCommand", base64.b64encode(TELL.encode("utf-16-le")).decode()],
                                 env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            threading.Thread(target=p.wait, daemon=True).start()
            return None
    return None


def tell_linux(title, text, address):
    from .server import open_in_windows
    clicks = address and b"--action" in subprocess.run(["notify-send", "--help"], capture_output=True, stdin=subprocess.DEVNULL).stdout  # older ones only show it
    body = html.escape(text, quote=False).replace("\\", "\\\\")  # the text may have markup and things like \n, the title may not
    p = subprocess.Popen(["notify-send", "--app-name=Qubane", "--icon=%s.svg" % ICON, *(["--action=default=Open"] if clicks else []), "--", title, body],
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)

    def wait():
        if p.communicate()[0].strip() == b"default":
            open_in_windows(address, page=True)
    threading.Thread(target=wait, daemon=True).start()
    return p


class Desktop:
    """Says when a chat is done or needs you, unless you're looking at Qubane."""

    def __init__(self, engine, address):
        self.engine, self.address, self.lock = engine, address, threading.Lock()
        self.windows = {}  # of the page: whether each can be seen, and how many streams of events it has
        self.news, self.timer, self.last, self.shown_now = {}, None, -GAP, []

    def shown(self):
        """What the settings page can offer here."""
        here = "windows" if windows.here() else "linux" if on_linux() else ""
        return {"system": here, "starts": can_start(), "tells": here == "windows" or bool(here and shutil.which("notify-send"))}

    # -- is anyone looking?

    @contextlib.contextmanager
    def window(self, name, seen):
        """As long as this stream of events is open, that window is. A closed or crashed one doesn't count for long."""
        with self.lock:
            w = self.windows.setdefault(name, {"streams": 0})
            w["streams"] += 1
        self.look(name, seen)
        try:
            yield
        finally:
            with self.lock:
                w["streams"] -= 1
                if not w["streams"]:
                    self.windows.pop(name, None)

    def look(self, name, seen):
        with self.lock:
            if name in self.windows:
                self.windows[name]["seen"] = seen
            old = self.shown_now if seen else []
            if seen:
                self.shown_now = []
        self._take_away(old)

    def _take_away(self, notices):
        for p in notices:
            if p.poll() is None:
                p.send_signal(signal.SIGINT)  # notify-send takes its notice away then

    def seen(self):
        with self.lock:
            return any(w.get("seen") for w in self.windows.values())

    # -- what happened

    def tell(self, cid, what):
        """what: one of SAYS. This only notes it, because the caller holds a lock."""
        if not self.engine.settings.notify or self.seen():
            return
        with self.lock:
            self.news[cid] = what
            if not self.timer:
                self.timer = threading.Timer(max(GATHER, self.last + GAP - time.monotonic()), self._send)
                self.timer.daemon = True
                self.timer.start()

    def _send(self):
        with self.lock:
            news, self.news, self.timer, self.last = self.news, {}, None, time.monotonic()
        if self.seen():
            return
        now = []
        for what in SAYS:
            for cid, said in news.items():
                chat, run = self.engine.store.chat(cid), self.engine.runs.get(cid)
                if said == what and chat and run and run.state == ("waiting" if what == "asks" else "idle"):  # else it went on meanwhile
                    now.append((cid, chat["title"], what))
        if not now:
            return
        if len(now) == 1:
            title, text = short(now[0][1]), SAYS[now[0][2]]
        else:
            title, text = "Qubane", "\n".join(["%s: %s" % (short(t, 40), SAYS[w]) for _, t, w in now[:3]] + (["and %d more" % (len(now) - 3)] if len(now) > 3 else []))
        try:
            p = tell(title, text, "%s&chat=%s" % (self.address, now[0][0]))
        except Exception:
            log.exception("a notice could not be shown")
            return
        if p:
            with self.lock:
                self.shown_now = [old for old in self.shown_now if old.poll() is None] + [p]

    def close(self):
        with self.lock:
            old, self.shown_now = self.shown_now, []
        self._take_away(old)


def short(text, most=60):  # Windows takes 63 characters
    text = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", text).split())
    return text if len(text) <= most else text[:most - 1].rstrip() + "\u2026"
