"""A terminal in a chat's container, for the user. It's the same shell and the same limits the model has."""

import base64
import contextlib
import fcntl
import os
import pty
import queue
import secrets
import selectors
import signal
import struct
import subprocess
import termios
import threading
import time

from . import inside
from .sandbox import SandboxError

KEPT = 200000   # bytes of earlier output that a page gets when it connects
ALONE = 600     # seconds that a terminal goes on without any page that shows it


class Terminals:
    def __init__(self, box):
        self.box, self.lock, self.open = box, threading.Lock(), {}

    def get(self, cid, start=False, size=(80, 24), ended=False):
        """ended: also one whose shell has ended, for what it still shows."""
        with self.lock:
            t = self.open.get(cid)
        if t and ended:
            return t
        if (not t or t.over.is_set()) and start:
            self.box.start(cid)  # outside the lock: this can take a while
            with self.lock:
                t = self.open.get(cid)
                if not t or t.over.is_set():
                    t = self.open[cid] = Terminal(self.box, cid, size)
        if not t or t.over.is_set():
            raise SandboxError("The terminal isn't running.")
        return t

    def close(self, cid):
        with self.lock:
            t = self.open.pop(cid, None)
        if t:
            t.end()

    def close_all(self):
        for cid in list(self.open):
            with contextlib.suppress(Exception):
                self.close(cid)


class Terminal:
    def __init__(self, box, cid, size):
        self.box, self.cid, self.mark, self.over, self.stopping = box, cid, secrets.token_hex(12), threading.Event(), threading.Event()
        self.lock, self.kept, self.pages, self.left = threading.Lock(), b"", set(), time.monotonic()
        self.master, slave = pty.openpty()
        try:
            self.proc = None
            self.resize(*size)
            self.proc = subprocess.Popen(["docker", "exec", "-it", "-e", "QUBANE_RUN=" + self.mark, "-e", "TERM=xterm-256color", "-e", "COLORTERM=truecolor", "-w", "/workspace",
                                          box.container(cid), "/bin/sh", "-c", inside.KEEP, "sh", "/bin/bash", "-i"], stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        except OSError as e:
            os.close(self.master)
            raise SandboxError("The terminal could not be started: %s" % e)
        finally:
            os.close(slave)
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self):
        try:
            with self.box.using(self.cid), selectors.DefaultSelector() as sel:
                sel.register(self.master, selectors.EVENT_READ)
                while not self.stopping.is_set():
                    if sel.select(1):
                        data = os.read(self.master, 65536)
                        if not data:
                            break
                        self._show(data)
                    elif not self.pages and time.monotonic() - self.left > ALONE:
                        break
        except OSError:  # the shell has ended, and with it the other side
            pass
        finally:
            self.over.set()
            with contextlib.suppress(Exception):
                self.box._stop_run(self.cid, self.mark)  # what was started in it and still runs
            with contextlib.suppress(OSError):
                self.proc.kill()
            self.proc.wait()
            with self.lock:
                pages, self.pages = self.pages, set()
                os.close(self.master)
            for q in pages:
                with contextlib.suppress(queue.Full):
                    q.put_nowait(None)

    def _show(self, data):
        with self.lock:
            self.kept = (self.kept + data)[-KEPT:]
            pages = list(self.pages)
        for q in pages:
            while not self.stopping.is_set() and q in self.pages:  # a page that can't keep up holds up the program, as in any terminal
                with contextlib.suppress(queue.Full):
                    q.put(data, timeout=1)
                    break

    def write(self, data):
        with self.lock:
            if self.over.is_set():
                raise SandboxError("The terminal isn't running.")
            fd = os.dup(self.master)
        try:  # not while holding the lock: a program that doesn't read can keep this waiting
            with selectors.DefaultSelector() as sel:
                os.set_blocking(fd, False)
                sel.register(fd, selectors.EVENT_WRITE)
                end = time.monotonic() + 10
                while data:
                    if time.monotonic() > end or self.over.is_set():
                        raise SandboxError("The program in the terminal doesn't take what you type.")
                    if sel.select(0.5):
                        with contextlib.suppress(BlockingIOError):
                            data = data[os.write(fd, data[:1024]):]
        except OSError:
            raise SandboxError("The terminal isn't running.")
        finally:
            os.close(fd)

    def resize(self, columns, rows):
        if self.over.is_set():
            return
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", max(2, min(1000, rows)), max(2, min(1000, columns)), 0, 0))
        if self.proc:
            with contextlib.suppress(OSError):
                os.kill(self.proc.pid, signal.SIGWINCH)

    def watch(self):
        """What the terminal shows, from what it still remembers on. Ends with the terminal."""
        q = queue.Queue(64)
        with self.lock:
            before = self.kept
            if not self.over.is_set():
                self.pages.add(q)
            else:
                q.put(None)
        try:
            yield {"output": base64.b64encode(before).decode()}
            while True:
                try:
                    data = q.get(timeout=15)
                except queue.Empty:
                    yield {}  # shows whether the page is still there
                    continue
                if data is None:
                    yield {"over": True}
                    return
                yield {"output": base64.b64encode(data).decode()}
        finally:
            with self.lock:
                self.pages.discard(q)
                self.left = time.monotonic()

    def end(self):
        self.stopping.set()
        self.thread.join(25)
