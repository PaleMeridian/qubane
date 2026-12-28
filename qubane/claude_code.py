"""Claude Code as a connection, with your Claude subscription."""

import contextlib
import http.client
import json
import os
import re

from .llm import ClaudeSessions, ModelError, ask
from .program import Program
from .sandbox import SandboxError

PLANS = {"pro": "Pro", "max": "Max", "team": "Team", "enterprise": "Enterprise"}


class ClaudeCode(Program, ClaudeSessions):
    id, name, short, keeps_in = "claude", "Claude Code", "claude", "claude-code"
    login = ("claude", "auth", "login", "--claudeai")
    opens, wrong = re.compile(r"OPEN (https://\S+)$"), re.compile(r"Couldn't log in: (.+)")

    def __init__(self, settings, box, on_change=lambda: None):
        super().__init__(settings)
        self._prepare(box, on_change)

    def account(self):
        return ", ".join(t for t in (self.who.get("email"), PLANS.get(self.who.get("plan"), self.who.get("plan"))) if t) if self.who else ""

    def explain(self, e):
        text = str(e)
        if e.kind == "authentication_error" or "/login" in text:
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

    def where(self):
        if not self.who:
            raise ModelError("authentication_error", "")
        self.start()
        return "http://localhost", self._socket()

    def _open(self, *args, **options):
        try:
            return super()._open(*args, **options)
        except ModelError as e:
            if e.kind != "connection" or not self.up or self._answers():
                raise
            self.up = False  # the container was stopped, such as by a restart of Docker
            return super()._open(*args, **options)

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
        self.stop()
        fine = not self.who or not self.has_image() or self._once("claude", "auth", "logout").returncode == 0
        with contextlib.suppress(OSError):
            os.remove(os.path.join(self.folder, "claude", ".credentials.json"))
        self._forget()
        return fine
