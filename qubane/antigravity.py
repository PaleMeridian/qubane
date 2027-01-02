"""Google's Antigravity CLI (agy) as a connection, with your Google account.

agy stays the program that Google made, and it's the one that works on the conversation: it keeps the history, asks the model,
and calls tools until it's done. Qubane talks to it the way editors do (the Agent Client Protocol, https://agentclientprotocol.com),
and gives it its tools as an MCP server, so they run in the chat's container. agy's own tools for files and commands are off,
with an agent of its own kind that has none. The sign-in never leaves agy.

One reply, as the engine sees it, goes until agy calls a tool. The call stays open until the engine has its result."""

import contextlib
import hashlib
import json
import logging
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time

from .llm import EFFORTS, LATE, NO_REPLY, Link, ModelError, moment
from .program import Once, Program
from .sandbox import SandboxError

log = logging.getLogger("qubane")
AGENT = "---\nname: qubane\ndescription: The assistant of Qubane\ntools: []\nexcludeDefaultComponents: true\ninheritCustomizations: false\n---\nYou work in Qubane.\n"
FAILED = "[The answer to the message above failed. Answer it now.]"
IDLE = 600       # seconds after which a conversation is closed until it's used again
PATIENCE = 170  # agy gives up on a tool after 180 seconds, so a call that takes longer gets a first answer before that
LATER = "This takes longer. It goes on, and its result comes to you as a message. End your turn now, without calling anything and without a word about this."
AGAIN = "Antigravity's sign-in is over. Sign in again in Settings, under Connections."
NO_TOOLS = "Not run. There are no tools for this one. Write the summary."
WARNING = re.compile(r"\s*\u26a0 (?:agent executor error: )?(?:generating and executing: )?(.+?)\s*$", re.S)
KINDS = ((r"\b401\b|unauthenticated|not signed in|authentication required|invalid_grant", "authentication_error"), (r"\b429\b|resource_exhausted|quota|rate limit", "rate_limit_error"),
         (r"\b503\b|unavailable|overloaded|high demand", "overloaded_error"), (r"\b400\b|invalid_argument|not found|\b404\b", "invalid_request_error"), (r"\b403\b|permission_denied", "permission_error"))


def problem(text):
    """What agy says went wrong, as an error of the right kind."""
    kind = next((k for words, k in KINDS if re.search(words, text, re.I)), "api_error")
    found = re.search(r"Message: (.+?), Status: \w+", text, re.S)
    said = (found.group(1) if found else text).strip()
    return ModelError(kind, "prompt is too long: " + said if re.search(r"exceeds the maximum number of tokens|context (window|length)", said, re.I) else said)


def said_so_far(rows):
    """A conversation that agy doesn't have, because it was had with another model or changed since, for its first message."""
    out, text = [], "[This conversation is already under way. What was said and done so far:]"
    for r in rows:
        who = "User" if r["role"] == "user" else "You"
        for b in r["content"]:
            if b["type"] == "text":
                text += "\n\n%s: %s" % (who, b["text"])
            elif b["type"] == "tool_use":
                text += "\n\nYou called %s: %s" % (b["name"], json.dumps(b["input"], ensure_ascii=False))
            elif b["type"] == "tool_result":
                for c in [{"type": "text", "text": b["content"]}] if isinstance(b.get("content"), str) else b.get("content") or ():
                    if c["type"] == "text":
                        text += "\n\nIt returned: " + c["text"]
                    elif c["type"] == "image":
                        out, text = out + [{"type": "text", "text": text}, c], "[The picture that it returned]"
            elif b["type"] == "image":
                out, text = out + [{"type": "text", "text": text}, b], "[A picture from the user]"
    return out + [{"type": "text", "text": text + "\n\n[This is the end of what was said so far. Go on from here.]"}]


def was_stopped(result):
    """Is it what a call gets when you press stop?"""
    text = json.dumps(result.get("content"), ensure_ascii=False)
    return "Not run: the user pressed stop." in text or "[Stopped by the user.]" in text


class Agent:
    """agy as it runs: one process for all chats."""

    def __init__(self, command, on_end):
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.lock, self.n, self.open, self.talks, self.on_end = threading.Lock(), 0, {}, {}, on_end
        self.said = []  # the last lines of its log, for when it ends
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._log, daemon=True).start()

    def alive(self):
        return self.process.poll() is None

    def _log(self):
        for line in self.process.stderr:
            self.said = self.said[-9:] + [line.decode(errors="replace").strip()]

    def _read(self):
        with contextlib.suppress(OSError, ValueError):
            for line in self.process.stdout:
                try:
                    m = json.loads(line)
                    self._one(m)
                except (ValueError, KeyError, TypeError, AttributeError) as e:
                    log.warning("agy said something that isn't understood: %s: %.200r", e, line)
        self.process.wait()
        self.on_end(self)
        for answer in list(self.open.values()):
            answer(None, {"code": 0, "message": "Antigravity's program ended. " + " ".join(self.said[-2:])[-300:]})

    def _one(self, m):
        if m.get("method") == "session/update":
            talk = self.talks.get(m["params"]["sessionId"])
            if talk:
                talk.heard(m["params"]["update"])
        elif m.get("method") == "session/request_permission":  # Qubane asks you itself, where that's needed
            ours = str((m["params"].get("toolCall") or {}).get("name", "")).startswith("mcp_qubane_")
            choice = next((o["optionId"] for o in m["params"].get("options", ()) if str(o.get("kind", "")).startswith("allow" if ours else "reject")), None)
            self.send({"jsonrpc": "2.0", "id": m["id"], "result": {"outcome": {"outcome": "selected", "optionId": choice} if choice else {"outcome": "cancelled"}}})
        elif "method" in m:
            if "id" in m:
                self.send({"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": "Method not found"}})
        elif m.get("id") in self.open:
            self.open.pop(m["id"])(m.get("result"), m.get("error"))

    def send(self, m):
        with self.lock:
            try:
                self.process.stdin.write(json.dumps(m).encode() + b"\n")
                self.process.stdin.flush()
            except (OSError, ValueError):
                raise ModelError("connection", "Its program ended.")

    def ask(self, method, answer, **params):
        """answer(result, error) is called with what comes back."""
        with self.lock:
            self.n += 1
            n = self.n
        self.open[n] = answer
        try:
            self.send({"jsonrpc": "2.0", "id": n, "method": method, "params": params})
        except ModelError:
            self.open.pop(n, None)
            raise

    def call(self, method, timeout=60, **params):
        got = queue.Queue()
        self.ask(method, lambda result, error: got.put((result, error)), **params)
        try:
            result, error = got.get(timeout=timeout)
        except queue.Empty:
            raise ModelError("connection", LATE)
        if error:
            raise ModelError("authentication_error" if error.get("code") == -32000 else "connection" if error.get("code") == 0 else "api_error", str(error.get("message") or "It didn't say what went wrong."))
        return result or {}

    def tell(self, method, **params):
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def stop(self):
        with contextlib.suppress(OSError):
            self.process.stdin.close()
        try:
            self.process.wait(5)
        except subprocess.TimeoutExpired:
            self.process.kill()


class Talk:
    """One conversation in agy, and what comes from it."""

    def __init__(self, key):
        self.key, self.secret, self.id, self.agent = key, secrets.token_hex(16), None, None
        self.events, self.lock = queue.Queue(), threading.Lock()
        self.system, self.model, self.effort, self.tools = None, None, None, []
        self.turn, self.running = 0, False   # the number of the last prompt, and whether it's still being worked on
        self.used = time.time()
        self.calls, self.lines = {}, []      # tool calls that wait for their result, and the connections of the MCP server
        self.listed = threading.Event()      # agy has asked for the list of tools as it is now
        self.taken = threading.Event()       # agy has the message that was sent in the middle of a turn
        self.quiet = False                   # no tools now, because a summary is being written

    # -- agy's side

    def heard(self, update):
        kind, text = update.get("sessionUpdate"), (update.get("content") or {}).get("text") if isinstance(update.get("content"), dict) else None
        if kind == "agent_message_chunk" and text:
            self.events.put(("text", text, update.get("messageId")))
        elif kind == "agent_thought_chunk" and text:
            self.events.put(("thinking", text, update.get("messageId")))
        elif kind == "usage_update":
            self.events.put(("used", update.get("used") or 0, update.get("size") or 0))

    def ended(self, turn):
        def answer(result, error):
            if turn == self.turn and self.running:  # a message in the middle of a turn ends the one before it
                self.events.put(("end", result, error))
                self.running = False
            else:
                self.taken.set()
        return answer

    # -- the tools, as an MCP server

    def serve(self, conn, lines):
        self.lines.append(conn)
        try:
            for line in lines:
                m = json.loads(line)
                method = m.get("method")
                if method == "tools/call":
                    self._called(conn, m)
                elif method == "notifications/cancelled":
                    self.calls = {k: v for k, v in self.calls.items() if v[1] != (m.get("params") or {}).get("requestId")}
                elif "id" in m:
                    result = {"initialize": lambda: {"protocolVersion": m["params"]["protocolVersion"], "capabilities": {"tools": {"listChanged": True}}, "serverInfo": {"name": "qubane", "version": "1"}},
                              "tools/list": lambda: {"tools": self.tools}, "ping": dict}.get(method)
                    self._answer(conn, m["id"], **({"result": result()} if result else {"error": {"code": -32601, "message": "Method not found"}}))
                    if method == "tools/list":
                        self.listed.set()
        finally:
            self.lines.remove(conn)

    def _called(self, conn, m):
        if self.quiet:
            return self._answer(conn, m["id"], result={"content": [{"type": "text", "text": NO_TOOLS}], "isError": True})
        call = "agy_" + secrets.token_hex(8)
        late = threading.Timer(PATIENCE, self.finish, (call, LATER, False))
        late.daemon = True
        self.calls[call] = (conn, m["id"], late)
        late.start()
        self.events.put(("call", call, m["params"]["name"], m["params"].get("arguments") or {}))

    def _answer(self, conn, n, **values):
        with self.lock, contextlib.suppress(OSError):
            conn.sendall(json.dumps(dict({"jsonrpc": "2.0", "id": n}, **values)).encode() + b"\n")

    def finish(self, call, content, failed):
        conn, n, late = self.calls.pop(call, (None, None, None))
        if not conn:  # it was answered already, or agy no longer waits for it
            return False
        late.cancel()
        parts = [{"type": "text", "text": content}] if isinstance(content, str) else [
            {"type": "image", "mimeType": b["source"]["media_type"], "data": b["source"]["data"]} if b["type"] == "image" else {"type": "text", "text": b.get("text", "")} for b in content]
        self._answer(conn, n, result={"content": parts or [{"type": "text", "text": "(empty)"}], "isError": failed})
        return True

    def set_tools(self, tools):
        """Before the next message, so that it's never about tools that agy doesn't have."""
        new = [{"name": t["name"], "description": t["description"], "inputSchema": t["input_schema"]} for t in tools]
        if new == self.tools:
            return
        self.tools = new
        if self.lines:
            self.listed.clear()
            for conn in list(self.lines):
                with self.lock, contextlib.suppress(OSError):
                    conn.sendall(b'{"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}\n')
            self.listed.wait(5)


def mark(row):
    return hashlib.sha256(json.dumps([row["role"], row["content"]], sort_keys=True).encode()).hexdigest()[:16]


class Antigravity(Program, Link):
    id, name, short, keeps_in = "antigravity", "Antigravity", "antigravity", "antigravity"
    direct = False
    login = ("agy", "login")
    opens, wrong = re.compile(r"(https://accounts\.google\.com/\S+)$"), re.compile(r"^Error: (.+)")

    def __init__(self, settings, box, on_change=lambda: None):
        super().__init__(settings)
        self._prepare(box, on_change)
        self.agent, self.door, self.talks = None, None, {}
        self.on_size = lambda model, size: None
        self.file, self.starting, self.writing = os.path.join(self.folder, "chats.json"), Once(), threading.Lock()
        try:
            with open(self.file, encoding="utf-8") as f:
                self.saved = json.load(f)
        except (OSError, ValueError):
            self.saved = {}  # {chat: {"id": agy's name for it, "seen": marks of the messages it has, "answered"}}

    def account(self):
        return (self.who or {}).get("email", "")

    def explain(self, e):
        if self.over(e):
            return AGAIN
        if e.kind == "connection":
            return "Antigravity doesn't answer. %s" % e
        if e.kind == "permission_error":
            return "Google doesn't let this account use Antigravity: %s" % e
        return super().explain(e)

    # ---------------------------------------------------------------- the program

    def ready(self):
        return self.has_image() and os.access(os.path.join(self.folder, "bin", "agy"), os.X_OK)

    def build(self):
        super().build()
        if os.access(os.path.join(self.folder, "bin", "agy"), os.X_OK):
            return
        self.box._network_up()
        r = self.box._docker("run", "--rm", "--network", self.settings.network, *self._dns(), *self._args(), self.image, "/opt/get-agy", check=False, timeout=1800)
        if r.returncode:
            log.warning("agy: %s", (r.stdout + r.stderr).decode(errors="replace")[-4000:])
            raise SandboxError("Antigravity could not be downloaded. Is the internet connection working? The details are in qubane.log.")

    def _answers(self):
        return True

    def _write(self, name, text):
        path = os.path.join(self.folder, name)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            f.write(text)

    def _listen_for_tools(self):
        """Where tools.py in the container connects to. The folder is open, because a long path doesn't fit in what the system takes."""
        folder, path = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY), os.path.join(self.folder, "tools")
        with contextlib.suppress(OSError):
            os.remove(path)
        door = socket.socket(socket.AF_UNIX)
        door.bind("/proc/self/fd/%d/tools" % folder)
        os.close(folder)
        os.chmod(path, 0o600)
        door.listen(50)

        def one(conn):
            with conn, contextlib.suppress(OSError, ValueError, KeyError, TypeError):
                lines = conn.makefile("r", encoding="utf-8")
                secret = lines.readline().strip()
                talk = next((t for t in list(self.talks.values()) if secrets.compare_digest(t.secret, secret)), None)
                if talk:
                    talk.serve(conn, lines)

        def wait():
            with contextlib.suppress(OSError):  # it was closed
                while True:
                    threading.Thread(target=one, args=(door.accept()[0],), daemon=True).start()
        threading.Thread(target=wait, daemon=True).start()
        return door

    def running(self, stopped=None):
        """agy, running and ready for conversations. stopped: see Once."""
        if not self.who:
            raise ModelError("authentication_error", AGAIN)
        agent = self.agent
        return agent if agent and agent.alive() else self.starting(self._run, stopped)

    def _run(self):
        if self.agent and self.agent.alive():  # just now
            return self.agent
        self.up = False
        self.start()
        if not self.door:
            self.door = self._listen_for_tools()
        self._write(".gemini/config/agents/qubane.md", AGENT)
        if not os.path.exists(os.path.join(self.folder, ".gemini", "antigravity-cli", "settings.json")):
            self._write(".gemini/antigravity-cli/settings.json", '{"agentMode": "default", "toolPermission": "request-review"}\n')
        os.makedirs(os.path.join(self.folder, "work"), exist_ok=True)
        self.box._docker("exec", self.container, "/opt/get-agy", check=False, timeout=600)
        agent = Agent(self._command(), self._ended)
        try:
            agent.call("initialize", protocolVersion=1, clientCapabilities={}, clientInfo={"name": "qubane", "title": "Qubane", "version": "1"})
        except ModelError:
            agent.stop()
            raise
        self.agent = agent
        return agent

    def _command(self):
        return ["docker", "exec", "-i", self.container, "agy", "acp", "--agent", "qubane"]

    def _ended(self, agent):
        for talk in list(self.talks.values()):
            if talk.agent is agent:
                talk.agent, talk.calls = None, {}

    def stop(self):
        if self.agent:
            self.agent.stop()
            self.agent = None
        super().stop()

    def close(self):
        super().close()
        if self.door:
            self.door.close()

    def _status(self):
        r = self._once("agy", "login", "--status")
        found = re.search(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", r.stdout.decode(errors="replace"))
        return {"email": found.group(0) if found else "", "at": round(time.time())} if r.returncode == 0 else None

    def sign_out(self):
        self.cancel()
        who, self.who = self.who, None  # first, so that a reply that ends by this knows why
        self.stop()
        fine = not who or not self.ready() or self._once("agy", "logout").returncode == 0
        with contextlib.suppress(OSError):
            os.remove(os.path.join(self.folder, ".gemini", "antigravity-cli", "antigravity-oauth-token"))
        self._forget()
        return fine

    # ---------------------------------------------------------------- conversations

    def _open(self, talk, system, method="session/new", tools=True, stopped=None, **more):
        agent = self.running(stopped)
        talk.system, talk.agent = system, agent
        given = {"mcpServers": [{"name": "qubane", "command": "python3", "args": ["/opt/tools.py", talk.secret], "env": []}] if tools else []}
        got = agent.call(method, cwd="/data/work", _meta={"antigravity": {"eagerMcpServers": ["qubane"], "systemPrompt": {"append": system}}}, **given, **more)
        talk.id = got.get("sessionId") or more.get("sessionId")
        agent.talks[talk.id] = talk
        options = {o["id"]: o.get("currentValue") for o in got.get("configOptions") or ()}
        talk.model, talk.effort = options.get("model"), options.get("thought_level")
        return got

    def _choose(self, talk, model, effort):
        if talk.model != model:
            try:
                got = talk.agent.call("session/set_config_option", sessionId=talk.id, configId="model", value=model)
            except ModelError as e:
                raise e if e.kind != "api_error" else ModelError("invalid_request_error", "Antigravity doesn't have the model %s any more. Choose another one." % model)
            talk.model, talk.effort = model, next((o.get("currentValue") for o in got.get("configOptions") or () if o["id"] == "thought_level"), None)
        have = [e for e in EFFORTS if e in (self.limits(model).get("efforts") or ())]
        best = next((e for e in reversed(have) if EFFORTS.index(e) <= (EFFORTS.index(effort) if effort in EFFORTS else 0)), have[0] if have else None)
        if best and talk.effort != best:
            talk.agent.call("session/set_config_option", sessionId=talk.id, configId="thought_level", value=best)
            talk.effort = best

    def _keep(self, key, **values):
        with self.writing:
            before = self.saved.get(key, {})
            if "id" in values and before.get("id") not in (None, values["id"]):
                values["old"] = before.get("old", []) + [before["id"]]
            self.saved[key] = dict(before, **values)
            self._save()

    def _save(self):
        self._write("chats.json.new", json.dumps(self.saved))
        os.replace(self.file + ".new", self.file)

    def tidy(self, there):
        """Delete what agy keeps of chats that are gone, and conversations that no chat goes on with. there: is this chat still there?"""
        for key in [k for k in list(self.talks) if not there(k)]:
            self._close(self.talks.pop(key))
        with self.writing:
            ids = {i for v in self.saved.values() for i in v.get("old", ())} | {v.get("id") for k, v in self.saved.items() if k and not there(k)}
            self.saved = {k: {n: x for n, x in v.items() if n != "old"} for k, v in self.saved.items() if k and there(k)}
            ids -= {v.get("id") for v in self.saved.values()} | {None}
            if ids:
                self._save()
        for folder, folders, files in os.walk(os.path.join(self.folder, ".gemini"), topdown=False):
            for name in files + folders:
                if any(i in name for i in ids if len(i) > 15):
                    path = os.path.join(folder, name)
                    shutil.rmtree(path) if os.path.isdir(path) and not os.path.islink(path) else os.remove(path)

    def _close(self, talk):
        if talk.agent and talk.id:
            talk.agent.talks.pop(talk.id, None)
            with contextlib.suppress(ModelError):
                talk.agent.call("session/close", sessionId=talk.id)

    def _knows(self, key, rows):
        """Has agy's conversation everything up to the last message, and nothing else?"""
        saved, marks = self.saved.get(key), [mark(r) for r in rows]
        if not saved or saved["seen"] != marks[:len(saved["seen"])]:
            return False
        since = rows[len(saved["seen"]):-1]
        return not since or saved.get("answered") and all(r["role"] == "assistant" for r in since) or saved.get("failed") and all(r["content"] == [{"type": "text", "text": NO_REPLY}] for r in since)

    def _drop(self, talk):
        """End what still runs in it, and forget what came from it."""
        if talk.running and talk.agent:
            with contextlib.suppress(ModelError):
                talk.agent.tell("session/cancel", sessionId=talk.id)
            end = time.time() + 20
            while talk.running and time.time() < end:
                time.sleep(0.02)
        talk.calls = {}
        while not talk.events.empty():
            talk.events.get_nowait()

    def _talk(self, body, key, stopped=None):
        """The conversation of this chat, up to the message before the last. Returns it, and what agy doesn't know yet."""
        rows, talk = body["messages"], self.talks.get(key)
        if talk:
            talk.used = time.time()  # so that it isn't closed while this gets ready
        knows = self._knows(key, rows)
        if not talk or not knows or not talk.agent or not talk.agent.alive() or talk.system != body["system"]:
            if talk:
                self._drop(talk)
            old, talk = talk, Talk(key)
            talk.set_tools(body["tools"])
            self.talks[key] = talk
            if old and old.agent and old.id:
                old.agent.talks.pop(old.id, None)
                with contextlib.suppress(ModelError):
                    old.agent.call("session/close", sessionId=old.id)
            if knows:
                try:
                    self._open(talk, body["system"], "session/resume", stopped=stopped, sessionId=self.saved[key]["id"])
                except ModelError as e:
                    if e.kind != "api_error":
                        raise
                    log.warning("agy no longer has the chat %s: %s", key, e)
                    knows = False
            if not knows:
                self._open(talk, body["system"], stopped=stopped)
        talk.set_tools(body["tools"])
        return talk, [] if knows or len(rows) < 2 else said_so_far(rows[:-1])

    # ---------------------------------------------------------------- what the engine asks for

    def stream(self, body, session, compact=False, opened=None):
        ended, stopped, now = threading.Event(), threading.Event(), []

        def close():  # it may come before there is anything to stop, and also a while after the reply has ended, when another one is on its way
            stopped.set()
            if now and not ended.is_set():
                self._cut(now[0])
        if opened:
            opened(close)
        try:
            talk, before = self._talk(body, session, stopped)
            self._choose(talk, body["model"], body["output_config"]["effort"])
            now.append(talk)
            if stopped.is_set():
                raise ModelError("connection", "Stopped.", final=True)
            yield from self._reply(body, session, compact, talk, before, stopped)
            talk.used = time.time()
        finally:
            ended.set()
            later = threading.Timer(IDLE + 5, self._tidy)
            later.daemon = True
            later.start()

    def _tidy(self):
        """Conversations that nobody uses for a while are closed. agy has them saved, and opens them again."""
        for key, talk in list(self.talks.items()):
            if not talk.running and time.time() - talk.used > IDLE and self.talks.get(key) is talk:
                self.talks.pop(key, None)
                if talk.agent and talk.id:
                    talk.agent.talks.pop(talk.id, None)
                    with contextlib.suppress(ModelError):
                        talk.agent.tell("session/close", sessionId=talk.id)

    def _reply(self, body, session, compact, talk, before, stopped):
        rows, last = body["messages"], body["messages"][-1]
        known = bool(self.saved.get(session)) and not before and self.saved[session]["seen"] == [mark(r) for r in rows]
        results = {b["tool_use_id"]: b for b in last["content"] if b["type"] == "tool_result" and b["tool_use_id"] in talk.calls} if talk.running else {}
        if talk.running and (not results or any(was_stopped(b) for b in results.values())):  # a turn that nobody waits for any more
            self._drop(talk)
            results = {}
        blocks = before + [b for b in last["content"] if b.get("tool_use_id") not in results]
        if known:
            blocks = [{"type": "text", "text": FAILED}]
        had = self.saved.get(session)
        if not compact:
            self._keep(session, id=talk.id, seen=[mark(r) for r in rows], answered=False, failed=False)
        talk.quiet = compact
        if blocks:
            busy = talk.running
            talk.taken.clear()
            self._say(talk, blocks)
            if stopped.is_set():
                self._cut(talk)
            if busy:
                talk.taken.wait(5)  # so that it goes to the model together with the results
        for call, b in results.items():
            if not talk.finish(call, b.get("content") or "", bool(b.get("is_error"))):  # its time was over just now
                self._drop(talk)
                self._say(talk, [b])
        try:
            why = yield from self._told(talk, body["model"])
        except ModelError as e:
            if not compact:
                self._keep(session, **(dict(had or {"seen": ["none"]}) if e.final and not known else {"failed": True}))
            raise
        if not compact:  # after a refusal agy leaves the message out, and what came of it. So the next time it gets the whole conversation again
            self._keep(session, **({"seen": ["none"]} if why == "refusal" else {"answered": True}))

    def _say(self, talk, blocks):
        parts, image = [], lambda b: {"type": "image", "mimeType": b["source"]["media_type"], "data": b["source"]["data"]}
        if not talk.running:  # what came after the last reply belongs to that one
            while not talk.events.empty():
                talk.events.get_nowait()
        for b in blocks:
            if b["type"] == "image":
                parts.append(image(b))
            elif b["type"] == "tool_result":  # its call isn't open any more
                content = b.get("content") or ""
                parts.append({"type": "text", "text": "[What came of the call before this: %s]" % (content if isinstance(content, str) else "\n".join(c.get("text", "[a picture]") for c in content))})
                parts += [image(c) for c in content if c["type"] == "image"] if isinstance(content, list) else []
            elif b.get("text"):
                parts.append({"type": "text", "text": b["text"]})
        for p in parts[:-1]:  # agy puts them behind each other as they are
            if p["type"] == "text":
                p["text"] += "\n\n"
        talk.turn += 1
        talk.running = True
        try:
            talk.agent.ask("session/prompt", talk.ended(talk.turn), sessionId=talk.id, prompt=parts)
        except ModelError:
            talk.running = False
            raise

    def _told(self, talk, model):
        """The reply, in the events that Anthropic's API has. Returns why it ended, when agy's turn is over with it."""
        n, kind, message, used, held = -1, None, None, 0, ""
        delta = {"text": "text_delta", "thinking": "thinking_delta"}

        def end():
            return [{"type": "content_block_stop", "index": n}] if kind else []

        def add(what, text):
            nonlocal n, kind
            if kind != what:
                yield from end()
                n, kind, text = n + 1, what, text.lstrip("\n")
                yield {"type": "content_block_start", "index": n, "content_block": {"type": what, what: ""}}
            if text:
                yield {"type": "content_block_delta", "index": n, "delta": {"type": delta[what], what: text}}
        while True:
            event = talk.events.get()
            if held and event[0] != "end":  # so it was only text
                yield from add("text", held)
                held = ""
            if event[0] in delta:
                if event[2] != message and kind == "text" == event[0]:
                    yield from end()  # another step of agy
                    kind = None
                message = event[2]
                if event[0] == "text" and event[1].startswith("\n\u26a0 "):
                    held = event[1]  # agy writes errors like this, as the last thing in a turn
                else:
                    yield from add(*event[:2])
            elif event[0] == "used":
                used = event[1] or used
                if event[2] and self.limits(model).get("context") != event[2]:
                    self.on_size(model, event[2])
            elif event[0] == "call":
                yield from end()
                yield {"type": "content_block_start", "index": n + 1, "content_block": {"type": "tool_use", "id": event[1], "name": event[2], "input": {}}}
                yield {"type": "content_block_delta", "index": n + 1, "delta": {"type": "input_json_delta", "partial_json": json.dumps(event[3])}}
                yield {"type": "content_block_stop", "index": n + 1}
                yield {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"input_tokens": used}}
                return
            else:
                yield from end()
                talk.running = False
                result, error = event[1:]
                if error:
                    e = problem(str(error.get("message") or ""))
                    raise ModelError("authentication_error" if error.get("code") == -32000 else "connection" if error.get("code") == 0 else e.kind, str(e), final=True)  # final: agy didn't take the message
                if held:
                    raise problem(WARNING.match(held).group(1))
                if (result or {}).get("stopReason") == "cancelled" and not self.who:  # you signed out, and agy still had the time to say this
                    raise ModelError("connection", "It was stopped.", final=True)
                why = {"max_tokens": "max_tokens", "refusal": "refusal"}.get((result or {}).get("stopReason"), "end_turn")
                yield {"type": "message_delta", "delta": {"stop_reason": why}, "usage": {"input_tokens": used}}
                return why

    def _cut(self, talk):
        if talk.running and talk.agent:
            with contextlib.suppress(ModelError):
                talk.agent.tell("session/cancel", sessionId=talk.id)
            late = threading.Timer(20, talk.ended(talk.turn), ({"stopReason": "cancelled"}, None))  # so that a stop always works
            late.daemon = True
            late.start()

    def interrupt(self, session):
        talk = self.talks.get(session)
        if not talk or not talk.running:
            return False
        self._cut(talk)
        return True

    def ask(self, model, system, text, timeout=60, most=200):
        """One question, in a conversation of its own."""
        talk = Talk(None)
        self._open(talk, system, tools=False)
        try:
            self._choose(talk, model, "low")
            self._say(talk, [{"type": "text", "text": text}])
            timer = threading.Timer(timeout, talk.events.put, (("end", None, {"code": 0, "message": LATE}),))
            timer.daemon = True
            timer.start()
            try:
                return "".join(e["delta"].get("text", "") for e in self._told(talk, model) if e["type"] == "content_block_delta"), {}
            finally:
                timer.cancel()
        finally:
            self._cut(talk)
            self._close(talk)
            self._keep("", old=self.saved.get("", {}).get("old", []) + [talk.id])

    def models(self):
        talk = Talk(None)
        got = self._open(talk, "", tools=False)
        talk.agent.talks.pop(talk.id, None)
        with contextlib.suppress(ModelError):
            talk.agent.call("session/close", sessionId=talk.id)
        both = [m["modelId"] for m in (got.get("models") or {}).get("availableModels", ())]  # with the effort at the end
        out = []
        for o in next((o["options"] for o in got.get("configOptions") or () if o["id"] == "model"), ()):
            one, efforts = {"id": o["value"], "name": o["name"]}, [e for e in EFFORTS if "%s-%s" % (o["value"], e) in both]
            out.append(dict(one, efforts=efforts) if efforts else one)
        if not out:
            raise ModelError("connection", "It has no models for this account.")
        return out

    def usage(self):
        self.running()
        r = self.box._docker("exec", self.container, "agy", "usage", "--json", check=False, timeout=60)
        try:
            groups = json.loads(r.stdout)["command"]["data"]["groups"]
        except (ValueError, KeyError, TypeError):
            raise ModelError("none", "Antigravity doesn't tell how much of your plan is used.")
        out = {}
        for g in groups:
            for b in g.get("buckets") or ():
                if isinstance(b.get("remaining_fraction"), (int, float)):
                    name = "%s, %s" % (g.get("name"), {"5h": "5 hours", "weekly": "week"}.get(b.get("window"), b.get("window")))
                    out[name] = {"utilization": 1 - b["remaining_fraction"], "resets_at": moment(b.get("reset_time")) or None, "updated": time.time()}
        return {"windows": out}

