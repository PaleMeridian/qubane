"""Settings: the defaults below, overridden by ~/qubane/settings.json."""

import ipaddress
import json
import os
import re
import threading
import urllib.parse

DEFAULTS = {
    "cpus": 0,                        # processor cores a chat may use, 0 = up to 4
    "memory_gb": 0,                   # memory a chat may use, 0 = up to 8 and never more than three quarters of what this Linux has
    "browser_gb": 0,                  # the same for the browser, which has a container of its own, 0 = up to 3
    "max_processes": 2048,
    "workspace_mb": 25 * 1024,        # the most a chat can use. The space is only taken when it's filled
    "temp_mb": 10 * 1024,             # the same for /tmp
    "changes_mb": 10 * 1024,          # the same for changes to "review changes" folders that aren't applied yet
    "archive_mb": 10 * 1024,
    "system_packages_mb": 4 * 1024,   # no more installs once a chat's extra system packages pass this
    "idle_stop_minutes": 60,          # stop containers that weren't used for this long, 0 = never
    "expire_days": 14,                # delete workspaces that weren't used for this long, 0 = never
    "min_free_gb": 3,                 # don't create new disks when C: has less than this left
    "dns": ["1.1.1.1", "8.8.8.8"],    # your router is blocked, so containers ask these instead
    "block": [],                      # more addresses to block, such as your router's public one
    "command_timeout": 120,
    "max_output_chars": 40000,
    "max_file_mb": 10,
    "image": "qubane-base:latest",
    "browser_image": "qubane-browser:latest",
    "network": "qubane",
    "helper": "/usr/local/libexec/qubane-helper",
    # The chat. These can also be changed on the web page.
    "anthropic_url": "https://api.anthropic.com",
    "anthropic_key": "",
    "openai_url": "https://api.openai.com/v1",
    "openai_key": "",
    "services": [],                   # others that work like one of these two: {"id", "name", "kind", "url", "key", "cache"} each. Added on the page
    "cache_anthropic": "1h",          # how long its API remembers a chat: 5m or 1h. Subagents always use 5m, because they don't pause
    "cache_openai": "30m",            # the same for OpenAI's API: 30m or 12h
    "limit_anthropic": 0,             # dollars that its API may cost in each period, 0 = no limit
    "period_anthropic": "day",        # day, week or month
    "limit_openai": 0,                # the same for OpenAI's API
    "period_openai": "day",
    "exa_url": "https://mcp.exa.ai/mcp",
    "exa_key": "",                    # optional: Exa works without one, with a daily limit
    "model": "",                      # for new chats. Empty: none yet, and the first connection brings one
    "replaced": "",                   # which of your models aren't offered any more, and what took their place. Until you have seen it
    "title_model": "",                # writes the titles of chats. Empty: the chat's own model. none: nobody, a title is the first words of the message
    "effort": "high",                 # for new chats: low, medium, high, xhigh or max
    "agent_models": [""],             # for subagents: the first is the default, and with more than one the model can choose. Empty: the same as the chat
    "agent_effort": "",
    "web_answers": True,              # The model's questions about long web pages are answered in a request of their own, so the pages don't fill up the chat
    "web_model": "",                  # the model that does it. Empty: the chat's own
    "agents_at_once": 0,              # how many subagents of one chat work at the same time, 0 = 4, or fewer on a small PC
    "gpu": False,                     # true: new chats can use the PC's graphics card
    "tools_off": [],                  # tools that are off in new chats
    "instructions": "",               # your own, added to Qubane's short ones in every chat
    "context_tokens": 1000000,        # how much a chat can hold at most. Less where the model takes in less
    "summarize_at_percent": 80,       # summarize a chat when it fills this much of that
    "late_tasks": "run",              # a scheduled task that was missed runs later (run), or not when it's more than late_seconds late (skip)
    "late_seconds": 3600,
    "messages": "step",               # a message you send while the model works goes along after the current tool call (step) or when the turn is over (turn)
    "theme": "auto",
    "reasoning": "closed",            # how reasoning is shown: open or closed
    "tool_calls": "closed",           # the same for tool calls
    "group_steps": False,             # true: steps that follow each other are folded under one line
    "notify": False,                  # true: a notice outside the page when a chat is done or needs you
    "web_port": 1184,                 # of the page
}
MAY_BE_ZERO = ("late_seconds", "idle_stop_minutes", "expire_days", "min_free_gb")
AUTOMATIC = ("cpus", "memory_gb", "browser_gb", "agents_at_once")  # 0: what suits the PC
MAY_BE_EMPTY = ("anthropic_key", "openai_key", "exa_key", "instructions", "agent_effort", "model", "title_model", "web_model", "replaced")
CACHES = {"anthropic": ("1h", "5m"), "openai": ("30m", "12h")}  # how long each kind of API can keep a chat cached. The first is the usual one
PERIODS = ("day", "week", "month")
CHOICES = {"cache_anthropic": CACHES["anthropic"], "cache_openai": CACHES["openai"], "period_anthropic": PERIODS, "period_openai": PERIODS, "late_tasks": ("run", "skip"), "messages": ("step", "turn"), "agent_effort": ("", "low", "medium", "high", "xhigh", "max"), "effort": ("low", "medium", "high", "xhigh", "max"), "reasoning": ("open", "closed"), "tool_calls": ("open", "closed")}
DISKS = ("workspace_mb", "temp_mb", "archive_mb", "changes_mb")
SERVICE = re.compile("other-[0-9a-f]{6}")  # what the ids of services look like
SECRET = ("anthropic_key", "openai_key", "exa_key")


def is_address(text):
    try:
        url = urllib.parse.urlsplit(text)
        return url.scheme in ("http", "https") and bool(url.hostname) and url.port != 0 and not re.search(r"\s", text)
    except ValueError:  # such as a port above 65535
        return False


class Settings:
    def __init__(self, data=None, **changes):
        self.saving = threading.Lock()
        self.data = os.path.realpath(os.path.expanduser(data or os.environ.get("QUBANE_DATA") or "~/qubane"))
        self.file = os.path.join(self.data, "settings.json")
        self.load(changes)

    def load(self, changes=()):
        values = {}
        try:
            with open(self.file, encoding="utf-8") as f:
                values = json.load(f)
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as e:
            raise ValueError("%s can't be read: %s" % (self.file, e))
        if not isinstance(values, dict):
            raise ValueError("%s must be a list of settings between { and }." % self.file)
        values.pop("small_model", None)  # a setting of 1.0.0
        values.update(changes)
        for name, value in values.items():
            self.check(name, value)
        self.__dict__.update(DEFAULTS)
        self.__dict__.update(values)

    def save(self, changes):
        """Change some settings, in settings.json and here. A value can be a function: it gets what is saved by then."""
        with self.saving:
            self._save({name: value(getattr(self, name)) if callable(value) else value for name, value in changes.items()})

    def _save(self, changes):
        for name, value in changes.items():
            self.check(name, value)
        values = {}
        if os.path.exists(self.file):
            with open(self.file, encoding="utf-8") as f:
                values = json.load(f)
        values.pop("small_model", None)
        values.update(changes)
        new = self.file + ".new"
        with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:  # it holds keys
            json.dump(values, f, indent=2, ensure_ascii=False)
        os.replace(new, self.file)
        self.__dict__.update(changes)

    def check(self, name, value):
        problem = lambda text: ValueError("%s in %s %s" % (name, self.file, text))
        if name not in DEFAULTS:
            raise problem("isn't a setting. The names are: %s." % ", ".join(DEFAULTS))
        default = DEFAULTS[name]
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise problem("must be true or false, without quotes.")
        elif name.startswith("limit_"):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not (value == 0 or 0.01 <= value <= 1e6):
                raise problem("must be an amount in dollars (0 = no limit), without quotes.")
        elif isinstance(default, int):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0 or value == 0 and name not in MAY_BE_ZERO + AUTOMATIC:
                raise problem("must be a number%s, without quotes." % (" (0 = never)" if name in MAY_BE_ZERO else " (0 = automatic)" if name in AUTOMATIC else " above 0"))
            if name in ("memory_gb", "browser_gb", "cpus") and 0 < value < 0.5:
                raise problem("must be 0.5 at least.")
            if isinstance(value, float) and name not in MAY_BE_ZERO + ("cpus", "memory_gb", "browser_gb"):
                raise problem("must be a whole number.")
            if name == "agents_at_once" and value > 50:
                raise problem("must be 50 at most.")
            if name in DISKS and not 16 <= value <= 1048576:
                raise problem("must be between 16 MB and 1 TB.")
        elif name == "services":
            if not isinstance(value, list) or not all(isinstance(v, dict) and all(isinstance(v.get(k), str) for k in ("id", "name", "kind", "url", "key")) and SERVICE.fullmatch(v["id"])
                                                      and v["kind"] in CACHES and v.get("cache", CACHES[v["kind"]][0]) in CACHES[v["kind"]] and v["name"].strip() and is_address(v["url"]) and (v.get("context") is None or type(v["context"]) is int and 1000 <= v["context"] <= 10000000) for v in value) or len({v["id"] for v in value}) < len(value):
                raise problem("must be a list of services, each with an id, name, kind, url and key.")
        elif name == "tools_off":
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise problem("must be a list of tool names.")
        elif name == "agent_models":
            if not isinstance(value, list) or not all(isinstance(v, str) and len(v) <= 200 and not re.search(r"[\s\[\],]", v) for v in value) or not 0 < len(value) <= 30 or len(set(value)) < len(value):
                raise problem("must be a list of different models, with at least one. An empty name stands for the chat's own model.")
        elif isinstance(default, list):
            try:
                assert isinstance(value, list)
                [ipaddress.IPv4Network(v, strict=False) if name == "block" else ipaddress.IPv4Address(v) for v in value]
            except (AssertionError, ValueError):
                raise problem('must be a list of addresses, such as ["203.0.113.7"].')
        elif not isinstance(value, str) or not value and name not in MAY_BE_EMPTY:
            raise problem("must be text.")
        elif name in CHOICES and value not in CHOICES[name]:
            raise problem("must be one of: %s." % ", ".join(CHOICES[name]))
        elif name.endswith("_url") and not is_address(value):
            raise problem("must be an address such as https://example.com.")
