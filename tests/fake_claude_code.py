"""A stand-in for Claude Code in its container, for fake_docker.py: the command "claude" for signing in, and the program behind the
socket (image/claude/sessions.py), which fake_claude.py plays.

Known: what the command prints as far as Qubane reads it (claude_code.py, tests/test_claude_code.py), and what the socket answers
(sessions.py). The names of a plan's limits are those of anthropics/claude-agent-sdk-python, src/claude_agent_sdk/types.py. What
Claude Code says about a used up plan and an old sign-in is as people reported it, so the real words may have changed."""

import contextlib
import json
import os
import re
import secrets
import select
import threading
import time
import urllib.parse

from tests.fake_claude import FakeClaude
from tests.fake_sign_in import SignInPage, Waiting, free_port

HOUR = 3600
OPENS = re.compile(r"OPEN (https?://\S+)$")  # for ClaudeCode.opens: the page here is no https


class FakeClaudeCode:
    WRONG = "Traceback (most recent call last):\n  File \"/opt/sessions.py\", line 34, in <module>\nImportError: cannot import name 'query' from 'claude_agent_sdk'"

    def __init__(self, port=0, email="me@example.com", plan="max"):
        self.page, self.claude = SignInPage(port, "Claude", email), FakeClaude()
        self.url, self.requests, self.plan = self.page.url, self.claude.requests, plan
        self.claude.echoes = True
        self.starts, self.server, self.ran = True, None, []  # ran: the commands
        self.back = 0  # the port that the sign-in page sends you back to. 0: another one each time
        self.windows, self.ended = {}, ""  # ended: what it said when it ended by itself
        self.limits(five_hour=0.12, seven_day=0.31)
        self.switches = {
            "plan almost used up": (lambda: self.limits(five_hour=0.93, seven_day=0.88), self.fresh),
            "plan used up": (self.used_up, self.fresh),
            "plan used up for a minute": (lambda: self.used_up(60), self.fresh),
            "week used up for Opus": (lambda: self.limits(five_hour=0.4, seven_day=0.7, seven_day_opus=1.0), self.fresh),
            "sign-in expired": (self.expire, lambda: self.wrong(None)),
            "signed out by Claude": (lambda: self.wrong(("error", 401, "api_error", "Not logged in \u00b7 Please run /login", {})), lambda: self.wrong(None)),
            "overloaded": (lambda: self.wrong(("error", 529, "overloaded_error", 'API Error: 529 {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}', {})), lambda: self.wrong(None)),
            "program can't start": (lambda: self.can_start(False), lambda: self.can_start(True)),
            "slow": (lambda: setattr(self.claude, "pace", 0.3), lambda: setattr(self.claude, "pace", 0)),
        }

    def close(self):
        self.stop()
        self.page.close()
        self.claude.close()

    # ---------------------------------------------------------------- what can be switched

    def wrong(self, trouble):
        self.claude.trouble = trouble

    def can_start(self, on):
        self.starts = on
        if not on and self.server:
            self.stop()
            self.ended = self.WRONG

    def limits(self, until=None, **used):
        """How much of the plan is used: five_hour, seven_day, seven_day_opus, seven_day_sonnet or overage, from 0 to 1.
        until: when the five hours are over, in seconds from now."""
        now = time.time()
        ends = {"five_hour": until or 2.5 * HOUR}
        self.windows = {name: {"utilization": part, "resets_at": int(now + ends.get(name, 3 * 24 * HOUR)), "updated": now} for name, part in used.items()}
        self.claude.plan = {"windows": self.windows, "now": now}

    def used_up(self, seconds=2.5 * HOUR):
        self.limits(seconds, five_hour=1.0, seven_day=0.64)
        ends = self.windows["five_hour"]["resets_at"]
        self.wrong(("error", 429, "rate_limit_error", "You've hit your limit \u00b7 resets %s (UTC)" % time.strftime("%-I:%M%p", time.gmtime(ends)).lower(), {}))
        if seconds < 600:
            trouble = self.claude.trouble

            def over():
                if self.claude.trouble is trouble:
                    self.fresh()
            later = threading.Timer(seconds, over)
            later.daemon = True
            later.start()

    def fresh(self):
        self.limits(five_hour=0.12, seven_day=0.31)
        self.wrong(None)

    def expire(self):
        self.wrong(("error", 401, "authentication_error", 'Failed to authenticate. API Error: 401 {"type":"error","error":{"type":"authentication_error",'
                    '"message":"OAuth token has expired. Please obtain a new token or refresh your existing token."}}', {}))

    # ---------------------------------------------------------------- its container

    def start(self, folder):
        """Returns what runs, or None, and what "docker logs" shows."""
        if not self.starts:
            return None, self.WRONG
        self.stop()
        self.ended = ""
        here = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)  # a long path doesn't fit in what the system takes
        path = "/proc/self/fd/%d/socket" % here
        with contextlib.suppress(OSError):
            os.remove(path)
        self.server = self.claude.on_socket(path)
        os.close(here)
        return self, ""

    def stop(self):
        server, self.server = self.server, None
        if server:
            server.shutdown()
            server.server_close()

    def run(self, words, folder, streams, ports):
        self.ran.append(words)
        do = {("auth", "login"): self._login, ("auth", "status"): self._status, ("auth", "logout"): self._logout}.get(tuple(words[1:3]))
        if words[0] != "claude" or not do:
            streams.complain("error: unknown command '%s'" % " ".join(words[1:]))
            return 1
        return do(self._saved(folder), streams, ports)

    @staticmethod
    def _saved(folder):
        return os.path.join(folder, "claude", ".credentials.json")

    def sign_in(self, folder):
        """As if you had signed in."""
        path = self._saved(folder)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump({"claudeAiOauth": {"accessToken": "stand-in-" + secrets.token_hex(16), "expiresAt": int((time.time() + 8 * HOUR) * 1000), "subscriptionType": self.plan}}, f)
        self.wrong(None)

    def _login(self, saved, streams, ports):
        waiting = Waiting(self.page)
        port, state = self.back or free_port(), secrets.token_urlsafe(32)  # after the line above, or both could get the same port
        ports[port] = waiting.port
        try:
            url = self.page.url + "/oauth/authorize?" + urllib.parse.urlencode({"code": "true", "client_id": "stand-in", "response_type": "code", "redirect_uri": "http://localhost:%d/callback" % port,
                                                                                "scope": "org:create_api_key user:profile user:inference", "code_challenge": secrets.token_urlsafe(32), "code_challenge_method": "S256", "state": state})
            streams.say("Opening browser to sign in\u2026\n\nOPEN %s\n" % url)  # the second is from image/claude/open-page
            streams.say("If the browser didn't open, visit: %s\nPaste code here if prompted > " % url)
            typed, got = b"", None
            while not got:
                if streams.over.is_set():
                    return 137
                if waiting.there.is_set():
                    got = waiting.got
                elif select.select([streams.input], [], [], 0.1)[0]:
                    data = os.read(streams.input.fileno(), 4096)
                    if not data:
                        return 1
                    typed += data
                    if b"\n" in typed:
                        code, _, given = typed.decode(errors="replace").strip().partition("#")
                        got = {"code": code, "state": given}
            if got.get("error"):
                wrong = "Authorization was denied: " + got["error"]
            elif got.get("state") != state:
                wrong = "Invalid code. Please make sure the full code was copied"
            elif not self.page.redeem(got["code"], state):
                wrong = "Request failed with status code 400"
            else:
                self.sign_in(os.path.dirname(os.path.dirname(saved)))
                streams.say("\nLogin successful.\n")
                return 0
            streams.say("\nCouldn't log in: %s\n" % wrong)
            return 1
        finally:
            waiting.close()

    def _status(self, saved, streams, ports):
        if not os.path.exists(saved):
            streams.say('{"loggedIn": false, "authMethod": "none", "apiProvider": "firstParty"}\n')
            return 1
        streams.say(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "email": self.page.email, "orgName": "Me", "subscriptionType": self.plan}) + "\n")
        return 0

    def _logout(self, saved, streams, ports):
        with contextlib.suppress(OSError):
            os.remove(saved)
        streams.say("Successfully logged out from your Anthropic account.\n")
        return 0
