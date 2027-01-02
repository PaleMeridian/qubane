"""Claude Code as a connection, with your Claude subscription."""

import contextlib
import glob
import http.client
import json
import logging
import os
import re
import shutil
import time

from .llm import ClaudeSessions, ModelError, ask
from .program import Program
from .sandbox import SandboxError

log = logging.getLogger("qubane")
PLANS = {"pro": "Pro", "max": "Max", "team": "Team", "enterprise": "Enterprise"}


class ClaudeCode(Program, ClaudeSessions):
    id, name, short, keeps_in = "claude", "Claude Code", "claude", "claude-code"
    login = ("claude", "auth", "login", "--claudeai")
    opens, wrong = re.compile(r"OPEN (https://\S+)$"), re.compile(r"Couldn't log in: (.+)")

    def __init__(self, settings, box, on_change=lambda: None):
        super().__init__(settings)
        self._prepare(box, on_change)
        shutil.rmtree(os.path.join(self.folder, "logs"), ignore_errors=True)  # written by 1.0.0

    def account(self):
        return ", ".join(t for t in (self.who.get("email"), PLANS.get(self.who.get("plan"), self.who.get("plan"))) if t) if self.who else ""

    def over(self, e):
        return super().over(e) or "/login" in str(e)

    def explain(self, e):
        text = str(e)
        if self.over(e):
            return "Claude Code's sign-in is over. Sign in again in Settings, under Connections."
        if e.kind == "connection":
            return "Claude Code doesn't answer. %s" % text
        return super().explain(e)

    def _socket(self):
        """The socket's path. A long one doesn't fit in what the system takes, so then it goes by way of the open folder."""
        path = os.path.join(self.folder, "socket")
        if len(path.encode()) < 100:
            return path
        if not hasattr(self, "opened"):
            self.opened = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY)
        return "/proc/self/fd/%d/socket" % self.opened

    def _there(self):
        return os.path.exists(self._socket())

    def _answers(self):
        try:
            conn, response = ask("http://localhost/usage", "GET", {}, timeout=5, path=self._socket())
            conn.close()
            return response.status == 200
        except (ModelError, OSError, http.client.HTTPException):
            return False

    def tidy(self, there):
        """Delete what Claude Code keeps of chats that are gone, and conversations that no chat goes on with. there: is this chat still there?"""
        with self.lock:
            if self._there() and self._answers():
                gone = [name for name in self._told("GET", "/chats")["chats"] if not there(name)]
                used = self._told("POST", "/forget", {"chats": gone})["used"]
            else:
                used = self._forget_saved(there)
            before = time.time() - (600 if None in used else 0)
            for path in glob.glob(os.path.join(glob.escape(self.folder), "claude", "projects", "*", "*.jsonl")):
                if os.path.basename(path)[:-6] not in used and os.path.getmtime(path) < before:
                    os.remove(path)

    def _told(self, method, path, body=None):
        conn, response = ask("http://localhost" + path, method, {}, body, timeout=60, path=self._socket())
        with contextlib.closing(conn):
            if response.status != 200:
                raise ModelError("connection", "%s: status %d" % (path, response.status))
            return json.loads(response.read())

    def _forget_saved(self, there):
        """The same while the container doesn't run."""
        path = os.path.join(self.folder, "work", "sessions.json")
        try:
            with open(path, encoding="utf-8") as f:
                saved = json.load(f)
        except (OSError, ValueError):
            return []
        left = {k: v for k, v in saved.items() if there(k[:-13])}
        if left != saved:
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(left, f)
            os.replace(path + ".tmp", path)
        return [v["cc_session"] for v in left.values()]

    def where(self, stopped=None):
        if not self.who:
            raise ModelError("authentication_error", "")
        self.start(stopped)
        return "http://localhost", self._socket()

    def _open(self, *args, **options):
        try:
            return super()._open(*args, **options)
        except ModelError as e:
            if e.kind != "connection" or not self.up or self._answers():
                raise
            self.up = False  # the container was stopped, such as by a restart of Docker
            return super()._open(*args, **options)

    def interrupt(self, session):
        return self.up and super().interrupt(session)  # while it's started, there is nothing to stop in it

    def code(self, text):
        """The code that Anthropic's page shows when it can't get back to Claude Code by itself."""
        now = self.signing
        if not now or not now["process"] or now["process"].poll() is not None:
            raise SandboxError("This sign-in isn't open any more. Start it again.")
        now["process"].stdin.write(text.strip().encode() + b"\n")
        now["process"].stdin.flush()

    def _status(self):
        try:
            who = json.loads(self._once("claude", "auth", "status", "--json").stdout)
        except ValueError:
            return None
        return {"email": who.get("email") or "", "plan": who.get("subscriptionType") or ""} if who.get("loggedIn") else None

    def sign_out(self):
        self.cancel()
        who, self.who = self.who, None  # first, so that a reply that ends by this knows why
        self.stop()
        fine = not who or not self.has_image() or self._once("claude", "auth", "logout").returncode == 0
        with contextlib.suppress(OSError):
            os.remove(os.path.join(self.folder, "claude", ".credentials.json"))
        self._forget()
        return fine
