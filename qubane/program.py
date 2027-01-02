"""A company's own program as a connection, such as Claude Code. It runs in a container of its own that has none of your files,
and no tools except the ones Qubane passes on, which run in the chat's container. You sign in on the company's own page: the
program opens it, and gets the answer. Qubane never sees your password, and doesn't read what the program saves."""

import concurrent.futures
import contextlib
import hashlib
import json
import logging
import os
import re
import socket
import subprocess
import threading
import time
import urllib.parse

from .llm import ModelError
from .sandbox import SandboxError

log = logging.getLogger("qubane")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FENCED = ("--init", "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "4096")


# Runs in the container: passes on what comes in to the port that the program has there, and what it answers.
PASS_ON = """
import os, socket, sys, threading
s = socket.create_connection(("localhost", int(sys.argv[1])), 10)
s.settimeout(None)
def there():
    while data := os.read(0, 65536):
        s.sendall(data)
threading.Thread(target=there, daemon=True).start()
while data := s.recv(65536):
    os.write(1, data)
"""


class Once:
    """Something that takes a while and that several want at the same time, such as starting a program. It's done once, and all
    get what comes of it. Who doesn't want to wait any more (stopped, an event) goes, and it goes on for the others."""

    def __init__(self):
        self.lock, self.now = threading.Lock(), None

    def __call__(self, work, stopped=None):
        with self.lock:
            if not self.now or self.now.done():
                self.now = concurrent.futures.Future()
                threading.Thread(target=self._do, args=(self.now, work), daemon=True).start()
            now = self.now
        while not concurrent.futures.wait([now], stopped and 0.1).done:
            if stopped.is_set():
                raise ModelError("connection", "Stopped.", final=True)
        return now.result()

    @staticmethod
    def _do(now, work):
        try:
            now.set_result(work())
        except BaseException as e:
            now.set_exception(e)


class Program:
    more = ()       # for tests: other arguments for docker
    short = ""      # its folder in image, and part of the names of its image and container
    keeps_in = ""   # its folder in Qubane's data
    login = ()      # the command that signs in
    opens = None    # finds the address of the page in what that command says
    wrong = None    # finds what went wrong in it

    def _prepare(self, box, on_change):
        self.box, self.on_change = box, on_change
        self.image = "qubane-%s:latest" % self.short
        self.folder = os.path.join(self.settings.data, self.keeps_in)
        self.container = "qubane-%s-%s" % (self.short, hashlib.sha256(self.settings.data.encode()).hexdigest()[:8])
        self.lock, self.up, self.begin = threading.Lock(), False, Once()
        self.signing = None   # while you sign in: {"step": "getting", "opening" or "waiting", "url", "problem", "process"}
        try:
            with open(os.path.join(self.folder, "account.json"), encoding="utf-8") as f:
                self.who = json.load(f)
        except (OSError, ValueError):
            self.who = None

    def connected(self):
        return bool(self.who)

    def identity(self):
        return self.who

    def over(self, e):
        """Does this error say that the sign-in is over?"""
        return e.kind == "authentication_error"

    # ---------------------------------------------------------------- the container

    def recipe(self):
        folder = os.path.join(HERE, "image", self.short)
        return hashlib.sha256(b"".join(open(os.path.join(folder, n), "rb").read() for n in sorted(os.listdir(folder)) if os.path.isfile(os.path.join(folder, n)))).hexdigest()[:16]

    def has_image(self):
        r = self.box._docker("image", "inspect", "-f", '{{index .Config.Labels "qubane.recipe"}}', self.image, check=False)
        return r.returncode == 0 and r.stdout.decode().strip() == self.recipe()

    def ready(self):
        return self.has_image()

    def build(self):
        if self.has_image():
            return
        r = self.box._docker("build", "-t", self.image, "--label", "qubane.recipe=" + self.recipe(), os.path.join(HERE, "image", self.short), check=False, timeout=1800)
        if r.returncode:
            log.warning("%s's image: %s", self.name, r.stderr.decode(errors="replace")[-4000:])
            raise SandboxError("%s could not be downloaded. Is the internet connection working? The details are in qubane.log." % self.name)

    def _there(self):
        return True

    def _args(self):
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        return ("--user", "%d:%d" % (os.getuid(), os.getgid()), "-v", self.folder + ":/data", *FENCED, *self.more)

    def _dns(self):
        return [a for address in self.settings.dns for a in ("--dns", address)]

    def start(self, stopped=None):
        """Its container, running and answering. It can reach the internet, but not your home network. stopped: see Once."""
        if not self.up or not self._there():
            self.begin(self._start, stopped)

    def _start(self):
        with self.lock:
            if self.up and self._there():
                return
            try:
                self.build()
                want = self.recipe()
                r = self.box._docker("container", "inspect", "-f", '{{.State.Running}} {{index .Config.Labels "qubane.recipe"}}', self.container, check=False)
                if r.stdout.decode().split() != ["true", want]:
                    self.box._docker("rm", "-f", self.container, check=False)
                    with contextlib.suppress(OSError):
                        os.remove(os.path.join(self.folder, "socket"))
                    self.box._network_up()
                    self.box._docker("run", "-d", "--name", self.container, "--label", "qubane.claude=1", "--label", "qubane.recipe=" + want, "--network", self.settings.network, *self._dns(), *self._args(), self.image)
                end = time.time() + 40
                while not self._answers():
                    if time.time() > end:
                        said = self.box._docker("logs", "--tail", "5", self.container, check=False)
                        raise ModelError("connection", "Its container doesn't start: " + (said.stderr + said.stdout).decode(errors="replace")[-400:])
                    time.sleep(0.2)
            except SandboxError as e:
                raise ModelError("connection", str(e))
            self.up = True

    def stop(self):
        with self.lock:
            self.up = False
            self.box._docker("stop", "-t", "5", self.container, check=False)

    # ---------------------------------------------------------------- signing in

    def shown(self):
        """What the page shows while you sign in."""
        now = self.signing
        return {k: now[k] for k in ("step", "url", "problem") if now[k]} if now else None

    def sign_in(self, wait=20):
        """Start the program's own sign-in. Returns the address to open, or None when that takes longer."""
        self.cancel()
        now = self.signing = {"step": "opening", "url": None, "problem": None, "process": None, "ready": threading.Event()}
        threading.Thread(target=self._sign_in, args=(now,), daemon=True).start()
        now["ready"].wait(wait)
        return now["url"]

    def _step(self, now, **values):
        if self.signing is now:
            now.update(values)
            self.on_change()

    def _sign_in(self, now):
        try:
            if not self.ready():
                self._step(now, step="getting")
                now["ready"].set()
                self.build()
                self._step(now, step="opening")
            if self.signing is not now:
                return
            name = self.container + "-sign-in"
            self.box._docker("rm", "-f", name, check=False)
            self.box._network_up()
            if self.signing is not now:
                return
            p = now["process"] = subprocess.Popen(["docker", "run", "--rm", "-i", "--name", name, "--label", "qubane.claude=1", "--network", self.settings.network, *self._dns(), *self._args(), self.image, *self.login],
                                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if self.signing is not now:  # cancelled just now, when there was nothing to end yet
                self._end(p)
            timer = threading.Timer(900, self.box._docker, ("rm", "-f", name), {"check": False})
            timer.daemon = True
            timer.start()
            said = []
            for line in p.stdout:
                line = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", line.decode(errors="replace")).strip()
                m = self.opens.match(line)
                if m and not now["url"]:
                    self._listen(now, name, m.group(1))
                    self._step(now, step="waiting", url=m.group(1))
                    now["ready"].set()
                elif line:
                    said.append(line)
            timer.cancel()
            if self.signing is not now:
                return
            if p.wait():
                wrong = next((m.group(1) for m in map(self.wrong.search, reversed(said)) if m), "It was closed before it was done.")
                return self._step(now, step="failed", problem="%s didn't sign you in: %s" % (self.name, wrong), url=None)
            who = self._status()
            if self.signing is not now:
                return
            if not who:
                return self._step(now, step="failed", problem="%s didn't save the sign-in. Try it again." % self.name, url=None)
            self.who = who
            with open(os.open(os.path.join(self.folder, "account.json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                json.dump(self.who, f)
            self.stop()  # one that still has the sign-in before this one
            self.signing = None
            self.on_change(signed=True)
        except Exception as e:
            if not isinstance(e, (SandboxError, ModelError)):
                log.exception("%s's sign-in", self.name)
            self._step(now, step="failed", problem=str(e), url=None)
        finally:
            now["ready"].set()
            if now.get("door"):
                with contextlib.suppress(OSError):
                    now["door"].shutdown(socket.SHUT_RDWR)  # else the port stays taken as long as a thread waits there for somebody to come
                now["door"].close()

    def _listen(self, now, name, url):
        """The page sends you back to a port of this PC, on which the program waits. That's in its container, so Qubane opens the
        same port here and passes on what comes."""
        try:
            back = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["redirect_uri"][0]
            port = urllib.parse.urlsplit(back).port
            door = now["door"] = socket.create_server(("127.0.0.1", port))
        except (KeyError, IndexError, ValueError, TypeError, OSError, OverflowError) as e:
            return log.warning("%s's sign-in can't come back by itself: %s", self.name, e)

        def one(conn):
            with conn, contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(["docker", "exec", "-i", name, "python", "-c", PASS_ON, str(port)], stdin=conn, stdout=conn, stderr=subprocess.DEVNULL, timeout=60)

        def wait():
            with contextlib.suppress(OSError):  # it was closed
                while True:
                    threading.Thread(target=one, args=(door.accept()[0],), daemon=True).start()
        threading.Thread(target=wait, daemon=True).start()

    def cancel(self):
        now, self.signing = self.signing, None
        if now and now["process"] and now["process"].poll() is None:
            self._end(now["process"])

    def _end(self, p):
        """End a sign-in. docker itself goes first, or it could still start the container after that was removed."""
        p.kill()
        self.box._docker("rm", "-f", self.container + "-sign-in", check=False)

    def _once(self, *command):
        """Run the program for one thing, in a container that is gone afterwards."""
        self.box._network_up()
        return self.box._docker("run", "--rm", "--network", self.settings.network, *self._dns(), *self._args(), self.image, *command, check=False, timeout=60)

    def _forget(self):
        with contextlib.suppress(OSError):
            os.remove(os.path.join(self.folder, "account.json"))
        self.who = None

    def close(self):
        """Qubane ends."""
        self.cancel()
        if self.up:
            self.stop()
