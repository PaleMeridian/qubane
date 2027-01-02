"""A stand-in for Google's Antigravity CLI in its container, for fake_docker.py: agy login, logout, usage and acp.

Its source isn't open. Known: the Agent Client Protocol (agentclientprotocol/agent-client-protocol, schema/v1/schema.json), how
Google's other program speaks it (google-gemini/gemini-cli, packages/cli/src/acp), and what Qubane was written against
(antigravity.py, tests/test_antigravity.py with the real agy): the names of the settings and models, the errors as text with a
warning sign at the end of a turn, and that a message in the middle of a turn ends the prompt before it and joins its work."""

import contextlib
import json
import os
import re
import secrets
import select
import socket
import threading
import time
import urllib.parse

from tests import directions
from tests.fake_sign_in import SignInPage, Waiting, free_port

HOUR = 3600
OPENS = re.compile(r"(http://127\.0\.0\.1:\d+/\S+)$")  # for Antigravity.opens
MODELS = {"gemini-4-neon": ("Gemini 4 Neon", ("low", "medium", "high", "xhigh")), "gemini-4-carbon": ("Gemini 4 Carbon", ("low", "medium", "high")), "gemini-4-flash": ("Gemini 4 Flash", ())}
NAMES = {400: "INVALID_ARGUMENT", 401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND", 429: "RESOURCE_EXHAUSTED", 500: "INTERNAL", 503: "UNAVAILABLE", 529: "UNAVAILABLE"}
TOKEN = (".gemini", "antigravity-cli", "antigravity-oauth-token")


class FakeAgy:
    def __init__(self, port=0, email="me@example.com"):
        self.page = SignInPage(port, "Google", email)
        self.url, self.requests, self.ran, self.script = self.page.url, [], [], []  # script: like that of fake_claude
        self.trouble, self.pace, self.open, self.asks = None, 0, [], True  # asks: for permission before each tool
        self.used, self.back = {}, 0  # back: the port that the sign-in page sends you back to. 0: another one each time
        self.fresh()
        self.switches = {
            "plan used up": (self.used_up, self.fresh),
            "sign-in expired": (lambda: self.wrong((401, "Request had invalid authentication credentials.")), lambda: self.wrong(None)),
            "signed out by Google": (lambda: self.wrong("signed out"), lambda: self.wrong(None)),
            "overloaded": (lambda: self.wrong((503, "The model is overloaded. Please try again later.")), lambda: self.wrong(None)),
            "not allowed for this account": (lambda: self.wrong((403, "Your account is not eligible for Antigravity.")), lambda: self.wrong(None)),
            "ends in the middle": (lambda: self.wrong("crash"), lambda: self.wrong(None)),
            "program can't start": (lambda: self.wrong("no start"), lambda: self.wrong(None)),
            "slow": (lambda: setattr(self, "pace", 0.3), lambda: setattr(self, "pace", 0)),
        }

    def close(self):
        self.stop()
        self.page.close()

    def wrong(self, trouble):
        self.trouble = trouble

    def limits(self, five_hours, week):
        """How much is left, from 0 to 1."""
        when = lambda seconds: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + seconds))
        self.used = {"command": {"name": "usage", "data": {"groups": [
            {"name": "Gemini models", "buckets": [{"window": "5h", "remaining_fraction": five_hours, "reset_time": when(3 * HOUR)}, {"window": "weekly", "remaining_fraction": week, "reset_time": when(90 * HOUR)}]},
            {"name": "Other models", "buckets": [{"window": "weekly", "remaining_fraction": 1, "reset_time": when(90 * HOUR)}]}]}}}

    def used_up(self):
        self.limits(0, 0.4)
        self.wrong((429, "You have exhausted your capacity on this model. Your quota will reset after 3h0m0s."))  # these words: gemini-cli, packages/core/src/utils/googleQuotaErrors.ts

    def fresh(self):
        self.limits(0.8, 0.9)
        self.wrong(None)

    # ---------------------------------------------------------------- its container and its command

    def start(self, folder):
        return self, ""

    def stop(self):
        for acp in list(self.open):
            acp.end()

    def signed(self, folder):
        return os.path.exists(os.path.join(folder, *TOKEN)) and self.trouble != "signed out"

    def sign_in(self, folder):
        """As if you had signed in, and the program was downloaded."""
        os.makedirs(os.path.join(folder, *TOKEN[:-1]), mode=0o700, exist_ok=True)
        with open(os.open(os.path.join(folder, *TOKEN), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write("stand-in-" + secrets.token_hex(16))
        self._get(folder)
        self.wrong(None)

    @staticmethod
    def _get(folder):
        os.makedirs(os.path.join(folder, "bin"), exist_ok=True)
        with open(os.open(os.path.join(folder, "bin", "agy"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o755), "w") as f:
            f.write("#!/bin/sh\n# tests/fake_agy.py plays it\n")

    def run(self, words, folder, streams, ports):
        self.ran.append(words)
        if words == ["/opt/get-agy"]:
            self._get(folder)
            streams.say("agy 0.0.0 (stand-in)\n")
            return 0
        if words[:2] == ["agy", "login"]:
            return self._status(folder, streams) if "--status" in words else self._login(folder, streams, ports)
        if words == ["agy", "logout"]:
            with contextlib.suppress(OSError):
                os.remove(os.path.join(folder, *TOKEN))
            return 0
        if words[:2] == ["agy", "usage"]:
            if not self.signed(folder):
                return self._status(folder, streams)
            streams.say(json.dumps(self.used) + "\n")
            return 0
        if words[:2] == ["agy", "acp"]:
            if self.trouble == "no start":
                streams.complain("agy: error while loading shared libraries: libstdc++.so.6: cannot open shared object file")
                return 127
            acp = Acp(self, folder, streams)
            self.open.append(acp)
            try:
                return acp.serve()
            finally:
                self.open.remove(acp)
        streams.complain("Error: unknown command " + " ".join(words))
        return 1

    def _status(self, folder, streams):
        if self.signed(folder):
            streams.say("Signed in as %s\n" % self.page.email)
            return 0
        streams.say("Error: not signed in\n")
        return 1

    def _login(self, folder, streams, ports):
        waiting = Waiting(self.page)
        port, state = self.back or free_port(), secrets.token_urlsafe(24)  # after the line above, or both could get the same port
        ports[port] = waiting.port
        try:
            streams.say("Opening your browser to sign in with Google...\n\n  %s/o/oauth2/auth?%s\n\n" % (self.page.url, urllib.parse.urlencode(
                {"client_id": "stand-in", "redirect_uri": "http://localhost:%d/auth/callback" % port, "response_type": "code", "scope": "openid email", "state": state})))
            while not waiting.there.wait(0.1):
                if streams.over.is_set():
                    return 137
            got = waiting.got
            if got.get("error"):
                streams.say("Error: authentication failed: %s\n" % got["error"])
            elif got.get("state") != state or not self.page.redeem(got["code"], state):
                streams.say("Error: authentication failed: oauth2: \"invalid_grant\" \"Malformed auth code.\"\n")
            else:
                self.sign_in(folder)
                streams.say("Signed in as %s\n" % self.page.email)
                return 0
            return 1
        finally:
            waiting.close()


class Wrong(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Acp:
    """One "agy acp": JSON lines on its input and output."""

    def __init__(self, agy, folder, streams):
        self.agy, self.folder, self.streams, self.lock = agy, folder, streams, threading.Lock()
        self.sessions, self.answers, self.n, self.code, self.over = {}, {}, 0, 0, False
        self.kept = os.path.join(folder, ".gemini", "antigravity-cli", "conversations")  # the real one keeps them in a form of its own

    def end(self, code=137):
        self.code = code
        for s in list(self.sessions.values()):
            s.close()
        self.over = True

    def serve(self):
        data = b""
        while not self.over and not self.streams.over.is_set():
            if not select.select([self.streams.input], [], [], 0.1)[0]:
                continue
            more = os.read(self.streams.input.fileno(), 65536)
            if not more:
                break
            data += more
            *lines, data = data.split(b"\n")
            for line in lines:
                m = json.loads(line)
                if "method" in m:
                    if m["method"] == "session/prompt":  # in the order in which they come
                        self._prompt(m)
                    else:
                        threading.Thread(target=self._one, args=(m,), daemon=True).start() if m["method"] in ("session/new", "session/resume") else self._one(m)
                elif m.get("id") in self.answers:
                    self.answers.pop(m["id"])(m.get("result"))
        for s in list(self.sessions.values()):
            s.close()
        return self.code

    def send(self, **m):
        with self.lock, contextlib.suppress(OSError, ValueError):
            if not self.over:
                self.streams.output.write(json.dumps(dict(jsonrpc="2.0", **m)).encode() + b"\n")

    def ask(self, method, params, answer):
        self.n += 1
        self.answers[self.n] = answer
        self.send(id=self.n, method=method, params=params)

    def _one(self, m):
        name = "on_" + m["method"].replace("/", "_")
        try:
            if not hasattr(self, name):
                raise Wrong(-32601, '"Method not found": ' + m["method"])
            result = getattr(self, name)(m.get("params") or {})
            if "id" in m:
                self.send(id=m["id"], result=result or {})
        except Wrong as e:
            if "id" in m:
                self.send(id=m["id"], error={"code": e.code, "message": str(e)})

    def on_initialize(self, p):
        return {"protocolVersion": min(1, p["protocolVersion"]), "agentCapabilities": {"loadSession": True, "promptCapabilities": {"image": True, "audio": False, "embeddedContext": True}, "mcpCapabilities": {"http": True, "sse": False},
                                                                                       "sessionCapabilities": {"resume": {}, "close": {}}},
                "authMethods": [{"id": "oauth-personal", "name": "Sign in with Google", "description": None}], "agentInfo": {"name": "agy", "title": "Antigravity", "version": "0.0.0-stand-in"}}

    def _signed(self):
        if not self.agy.signed(self.folder):
            raise Wrong(-32000, "Authentication required")  # this number: ErrorCode in the schema

    def on_session_new(self, p):
        self._signed()
        if not os.path.isabs(p["cwd"]):
            raise Wrong(-32602, "Invalid params: cwd must be an absolute path")
        return self._begin(secrets.token_hex(16), p, [])

    def on_session_resume(self, p):
        self._signed()
        kept = self._kept(p["sessionId"])
        if kept is None:
            raise Wrong(-32002, "Resource not found: " + p["sessionId"])
        return self._begin(p["sessionId"], p, kept)

    def _begin(self, sid, p, history):
        s = self.sessions[sid] = Session(self, sid, history, ((p.get("_meta") or {}).get("antigravity") or {}).get("systemPrompt"))
        for server in p.get("mcpServers") or ():
            s.connect(server)
        return dict({"sessionId": sid} if p.get("sessionId") is None else {}, configOptions=s.options(), models={"currentModelId": s.model, "availableModels": [
            {"modelId": m + ("-" + e if e else ""), "name": title + (" (%s)" % e if e else "")} for m, (title, efforts) in MODELS.items() for e in efforts or ("",)]})

    def session(self, p):
        if p.get("sessionId") not in self.sessions:
            raise Wrong(-32002, "Resource not found: %s" % p.get("sessionId"))
        return self.sessions[p["sessionId"]]

    def on_session_set_config_option(self, p):
        s = self.session(p)
        choices = {o["value"] for one in s.options() if one["id"] == p["configId"] for o in one["options"]}
        if p["value"] not in choices:
            raise Wrong(-32602, "Invalid params: unknown value %s for %s" % (p["value"], p["configId"]))
        if p["configId"] == "model":
            s.model, efforts = p["value"], MODELS[p["value"]][1]
            s.effort = s.effort if s.effort in efforts else (efforts or (None,))[0]
        else:
            s.effort = p["value"]
        return {"configOptions": s.options()}

    def on_session_cancel(self, p):
        if p.get("sessionId") in self.sessions:
            self.sessions[p["sessionId"]].cancel()

    def on_session_close(self, p):
        self.session(p).close()
        del self.sessions[p["sessionId"]]

    def _prompt(self, m):
        try:
            self._signed()
            s = self.session(m["params"])
        except Wrong as e:
            return self.send(id=m["id"], error={"code": e.code, "message": str(e)})
        self.agy.requests.append({"path": "session/prompt", "body": dict(m["params"], model=s.model, effort=s.effort, system=s.system)})
        s.prompt(m["id"], m["params"]["prompt"])

    def _kept(self, sid):
        try:
            with open(os.path.join(self.kept, sid + ".json")) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def keep(self, s):
        with self.lock:
            os.makedirs(self.kept, exist_ok=True)
            with open(os.path.join(self.kept, s.id + ".json.new"), "w") as f:
                json.dump(s.history, f)
            os.replace(f.name, f.name[:-4])



class Session:
    def __init__(self, acp, sid, history, system):
        self.acp, self.id, self.history, self.system = acp, sid, history, system  # history: (who, text), as directions.py wants it
        self.model, self.effort, self.tools = "gemini-4-neon", "high", {}
        self.turn, self.cancelled, self.waiting = None, threading.Event(), []  # turn: the prompt that is worked on. waiting: what was said meanwhile
        self.lock, self.servers, self.messages, self.began = threading.Lock(), [], 0, 0  # began: where in the history this turn starts

    def options(self):
        select = lambda i, name, value, options: {"id": i, "name": name, "category": i, "type": "select", "currentValue": value, "options": [{"value": v, "name": n} for v, n in options]}
        out, efforts = [select("model", "Model", self.model, [(m, t[0]) for m, t in MODELS.items()])], MODELS[self.model][1]
        return out + ([select("thought_level", "Thinking", self.effort, [(e, e.title()) for e in efforts])] if efforts else [])

    # -- its MCP servers

    def connect(self, server):
        """Qubane's own is a small program in the container that only passes on what is said to a socket (image/antigravity/tools.py)."""
        if server.get("args", ())[:1] != ["/opt/tools.py"]:
            return
        here = os.open(self.acp.folder, os.O_RDONLY | os.O_DIRECTORY)
        s = socket.socket(socket.AF_UNIX)
        s.connect("/proc/self/fd/%d/tools" % here)
        os.close(here)
        s.sendall(server["args"][1].encode() + b"\n")
        client = Tools(s, server["name"])
        self.servers.append(client)
        client.call("initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "agy", "version": "0.0.0"})
        client.tell("notifications/initialized")
        client.look()

    def close(self):
        self.cancel()
        for s in self.servers:
            s.close()

    def cancel(self):
        self.cancelled.set()
        for s in self.servers:
            s.cancel()

    # -- a turn

    def update(self, what, **values):
        self.acp.send(method="session/update", params={"sessionId": self.id, "update": dict(values, sessionUpdate=what)})

    def prompt(self, n, parts):
        text = [("user", p["text"]) for p in parts if p["type"] == "text"] + [("picture", "") for p in parts if p["type"] == "image"]
        with self.lock:
            if self.turn is not None:  # the one before ends here, and this one goes on with its work
                self.acp.send(id=self.turn, result={"stopReason": "end_turn"})
                self.waiting += text
                self.turn = n
                return
            self.turn = n
            self.cancelled.clear()
        self.began = len(self.history)
        self.history += text
        threading.Thread(target=self._work, daemon=True).start()

    def _work(self):
        why = "end_turn"
        try:
            while True:
                why = self._reply()
                with self.lock:
                    if why == "tools" or self.waiting and why == "end_turn":
                        self.history += self.waiting
                        self.waiting = []
                        continue
                    n, self.turn = self.turn, None
                    break
        except EOFError:  # it crashed
            return self.acp.end(2)
        if why == "refusal":  # "everything that comes after it won't be included in the next prompt": StopReason in the schema
            del self.history[self.began:]
        self.history, self.waiting = self.history + self.waiting, []
        self.acp.keep(self)
        self.acp.send(id=n, result={"stopReason": why})

    def say(self, kind, text):
        self.messages += 1
        for piece in [text[i:i + 24] for i in range(0, len(text), 24)]:
            if self.cancelled.is_set():
                return
            self.update(kind, content={"type": "text", "text": piece}, messageId="%s-%d" % (self.id[:8], self.messages))
            if self.acp.agy.pace:
                time.sleep(self.acp.agy.pace)

    def fail(self, status, message):
        """How agy tells what the model's service said: as text, and then the turn ends as if nothing was wrong."""
        self.say_whole("\n\u26a0 agent executor error: generating and executing: Error %d, Message: %s, Status: %s, Details: []" % (status, message, NAMES.get(status, "UNKNOWN")))
        return "end_turn"

    def say_whole(self, text):
        self.messages += 1
        self.update("agent_message_chunk", content={"type": "text", "text": text}, messageId="%s-%d" % (self.id[:8], self.messages))

    def _reply(self):
        """One answer of the model. Returns why the turn ended, or "tools" when it goes on after some."""
        agy, wrong = self.acp.agy, self.acp.agy.trouble
        if wrong == "crash":
            self.say("agent_message_chunk", "I'll look into")
            self.acp.streams.complain("panic: runtime error: invalid memory address or nil pointer dereference")
            raise EOFError
        if isinstance(wrong, tuple):
            return self.fail(*wrong)
        if "title" in str(self.system).lower() and not self.servers:
            blocks = [("text", "A fitting title")]
        elif "You read one web page" in str(self.system):
            blocks = [("text", "It costs 42 euros.")]
        else:
            blocks = agy.script.pop(0) if agy.script else directions.reply([h for h in self.history if h[0] != "picture"])
        why, results = "end_turn", []
        for b in blocks:
            if self.cancelled.is_set():
                break
            if b[0] == "wait":
                self.cancelled.wait(b[1])
            elif b[0] == "text":
                self.say("agent_message_chunk", b[1])
            elif b[0] == "think":
                self.say("agent_thought_chunk", b[1])
            elif b[0] == "tool":
                results.append(("result", self._tool(b[1], b[2])))
            elif b[0] == "error":
                return self.fail(503 if b[1] == 529 else b[1], b[3])
            elif b[0] in ("break", "error-in-reply"):
                return self.fail(503, b[1])
            elif b[0] == "cut":
                self.acp.streams.complain("panic: runtime error: invalid memory address or nil pointer dereference")
                raise EOFError
            elif b[0] in ("limit", "refuse"):
                why = {"limit": "max_tokens", "refuse": "refusal"}[b[0]]
        self.history.append(("assistant", ""))
        self.history += results
        self.update("usage_update", used=1000 + sum(len(t) // 4 for _, t in self.history), size=1048576)
        return "cancelled" if self.cancelled.is_set() else "tools" if results and why == "end_turn" else why

    def _tool(self, name, given):
        server = next((s for s in self.servers if name in s.tools), None)
        call, full = "%s-%d" % (name, time.time() * 1000), "mcp_%s_%s" % (server.name if server else "x", name)
        about = {"toolCallId": call, "title": name, "name": full, "kind": "other", "status": "pending", "rawInput": given}
        self.update("tool_call", **about)
        if not server:
            return 'Tool "%s" not found.' % full
        if self.acp.agy.asks:
            there, chosen = threading.Event(), []
            self.acp.ask("session/request_permission", {"sessionId": self.id, "toolCall": about, "options": [
                {"optionId": "proceed_once", "name": "Allow", "kind": "allow_once"}, {"optionId": "proceed_always", "name": "Always allow", "kind": "allow_always"}, {"optionId": "cancel", "name": "Reject", "kind": "reject_once"}]},
                lambda result: (chosen.append((result or {}).get("outcome", {})), there.set()))
            while not there.wait(0.1):
                if self.cancelled.is_set() or self.acp.over:
                    return "Cancelled."
            if not str(chosen[0].get("optionId", "")).startswith("proceed"):
                self.update("tool_call_update", toolCallId=call, status="failed")
                return "The user didn't allow this tool."
        self.update("tool_call_update", toolCallId=call, status="in_progress")
        result = server.call("tools/call", name=name, arguments=given)
        self.update("tool_call_update", toolCallId=call, status="failed" if result.get("isError") else "completed", content=[{"type": "content", "content": c} for c in result.get("content", ())])
        return json.dumps(result.get("content"), ensure_ascii=False)


class Tools:
    """An MCP client on a socket."""
    PATIENCE = 180  # seconds that agy waits for a tool

    def __init__(self, conn, name):
        self.conn, self.name, self.n, self.open, self.tools, self.lock = conn, name, 0, {}, {}, threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        with contextlib.suppress(OSError, ValueError):
            for line in self.conn.makefile("r", encoding="utf-8"):
                m = json.loads(line)
                if m.get("method") == "notifications/tools/list_changed":
                    threading.Thread(target=self.look, daemon=True).start()
                elif "method" not in m and m.get("id") in self.open:
                    there, got = self.open.pop(m["id"])
                    got.append(m)
                    there.set()
        self.cancel(tell=False)

    def tell(self, method, **params):
        with self.lock, contextlib.suppress(OSError):
            self.conn.sendall(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}).encode() + b"\n")

    def call(self, method, **params):
        with self.lock:
            self.n += 1
            n, there, got = self.n, threading.Event(), []
            self.open[n] = there, got
            with contextlib.suppress(OSError):
                self.conn.sendall(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params}).encode() + b"\n")
        if not there.wait(self.PATIENCE):
            self.open.pop(n, None)
            self.tell("notifications/cancelled", requestId=n, reason="timeout")
            return {"isError": True, "content": [{"type": "text", "text": "The tool didn't answer in time."}]}
        return got[0].get("result") or {"isError": True, "content": [{"type": "text", "text": json.dumps(got[0].get("error"))}]}

    def look(self):
        self.tools = {t["name"]: t for t in self.call("tools/list").get("tools", ())}

    def cancel(self, tell=True):
        """Nobody waits for what is still open."""
        for n, (there, got) in list(self.open.items()):
            self.open.pop(n, None)
            got.append({"error": {"message": "Cancelled."}})
            there.set()
            if tell:
                self.tell("notifications/cancelled", requestId=n, reason="cancelled")

    def close(self):
        with contextlib.suppress(OSError):
            self.conn.shutdown(socket.SHUT_RDWR)
        self.conn.close()
