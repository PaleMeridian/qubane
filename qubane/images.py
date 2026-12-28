"""The images that containers are made from. They're built in the background, so the page is there at once: the one all chats
share as soon as Qubane starts, and the browser's when a chat first uses it. A newer version of Qubane can have other recipes
for them. Until the new one is done, the old one is used."""

import hashlib
import logging
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time

from .sandbox import SandboxError

log = logging.getLogger("qubane")
HERE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "image")
FILES = {"base": ("Dockerfile", "packages.txt"), "browser": ("browser.Dockerfile", "get-camoucat.py")}
CALLED = {"base": "the programs for your chats", "browser": "the browser"}
SIZES = {"base": "about 600 MB", "browser": "about 1.4 GB"}


class Images:
    def __init__(self, box):
        self.box, self.lock, self.building = box, threading.Lock(), {}
        self.problems = {}  # why the last try failed
        self.on_change = lambda: None

    def name(self, which):
        return self.box.settings.image if which == "base" else self.box.settings.browser_image

    def files(self, which):
        extra = os.path.join(self.box.settings.data, "extra-packages.txt")
        return [os.path.join(HERE, n) for n in FILES[which]] + ([extra] if which == "base" and os.path.exists(extra) else [])

    def recipe(self, which):
        found = hashlib.sha256(b"%d %d" % (os.getuid(), os.getgid()) if which == "base" else b"")
        for path in self.files(which):
            with open(path, "rb") as f:
                found.update(f.read())
        return found.hexdigest()[:16]

    def there(self, which):
        """The recipe it was made from, "" when that isn't known, or None when there is no image."""
        r = self.box._docker("image", "inspect", "-f", '{{index .Config.Labels "qubane.recipe"}}', self.name(which), check=False)
        said = r.stderr.decode(errors="replace").strip()
        if r.returncode and "no such" not in said.lower() and "not found" not in said.lower():
            raise SandboxError("Docker: " + (said or "exit code %d" % r.returncode))
        return None if r.returncode else r.stdout.decode().strip()

    def possible(self, which):
        return which != "browser" or platform.machine() in ("x86_64", "AMD64")

    def prepare(self):
        """When Qubane starts: what every chat needs, and newer versions of what is there already."""
        for which in FILES:
            try:
                there = self.there(which)
            except SandboxError as e:
                self.problems[which] = str(e)
                continue
            if self.possible(which) and there != self.recipe(which) and (there is not None or which == "base"):
                self.begin(which)

    def begin(self, which):
        with self.lock:
            now = self.building.get(which)
            if not now:
                now = self.building[which] = {"step": 0, "of": 0, "since": time.time(), "over": threading.Event()}
                self.problems.pop(which, None)
                threading.Thread(target=self._work, args=(which, now), daemon=True).start()
        self.on_change()
        return now

    def _work(self, which, now):
        def said(line):
            m = re.search(r"\[(?:[\w-]+ )?(\d+)/(\d+)\]", line) or re.match(r"Step (\d+)/(\d+)", line)
            if m and (int(m.group(1)), int(m.group(2))) > (now["step"], now["of"]) and int(m.group(2)) >= now["of"]:
                now["step"], now["of"] = int(m.group(1)), int(m.group(2))
                self.on_change()
        try:
            self.build(which, said)
        except (SandboxError, OSError) as e:
            self.problems[which] = str(e)
        finally:
            with self.lock:
                del self.building[which]
            now["over"].set()
            self.on_change()

    def build(self, which, said=None, fresh=False):
        """Build it now. said(line) gets what Docker tells. fresh: look for newer versions of what it's based on."""
        if not self.possible(which):
            raise SandboxError("The browser Camoucat is only made for 64-bit Intel and AMD processors.")
        with tempfile.TemporaryDirectory() as folder:
            for path in self.files(which):
                shutil.copy(path, folder)
            args = ["docker", "build", "--progress", "plain", "-t", self.name(which), "--label", "qubane.recipe=" + self.recipe(which), "-f", os.path.join(folder, FILES[which][0])]
            if which == "base":
                args += ["--build-arg", "AGENT_UID=%d" % os.getuid(), "--build-arg", "AGENT_GID=%d" % os.getgid()]
            last = []
            with subprocess.Popen([*args, *(["--pull"] if fresh else []), folder], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace") as p:
                for line in p.stdout:
                    last = last[-60:] + [line]
                    if said:
                        said(line)
        if p.returncode:
            log.warning("the image %s could not be built:\n%s", self.name(which), "".join(last))
            text = "".join(last)
            why = "There is no space left on the disk." if re.search("no space left", text, re.I) else "It's no longer there for this version of Qubane. Update Qubane, then try it again." if re.search(r"HTTP Error 4(04|10)|status code: 404|\b404\s+Not Found|manifest unknown|No matching distribution", text) else "Is the internet connection working?" if re.search(r"dial tcp|lookup |Temporary failure|Could not resolve|timed out|(i/o|handshake) timeout|Client\.Timeout|deadline exceeded|Could not connect", text) else "The details are in qubane.log."
            raise SandboxError("Getting %s didn't work. %s" % (CALLED[which], why))
        subprocess.run(["docker", "image", "prune", "-f", "--filter", "label=qubane.image"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # the one before

    def text(self, which):
        """How far it is."""
        now = self.building.get(which)
        return "%s%s" % (CALLED[which], ", step %d of %d" % (now["step"], now["of"]) if now and now["of"] else "")

    def need(self, which, cancel=None, told=None):
        """Wait until it's there. told(text) is called when that takes a while."""
        if self.there(which) is not None:
            return
        now = self.begin(which)
        if told:
            told("Getting %s, %s. This happens once." % (CALLED[which], SIZES[which]))
        while not now["over"].wait(0.3):
            if cancel is not None and cancel.is_set():  # it goes on in the background
                raise SandboxError("Not run: the user pressed stop.")
        if self.there(which) is None:
            raise SandboxError(self.problems.get(which) or "Getting %s didn't work." % CALLED[which])

    def shown(self):
        """What the page shows: only while something is being got that a chat has to wait for, or when that failed."""
        out = []
        for which in FILES:
            now, problem = self.building.get(which), self.problems.get(which)
            if now:
                out.append({"id": which, "text": "Getting " + self.text(which), "part": now["step"] / now["of"] if now["of"] else 0, "problem": ""})
            elif problem and which == "base":
                out.append({"id": which, "text": "", "part": 0, "problem": problem})
        return out
