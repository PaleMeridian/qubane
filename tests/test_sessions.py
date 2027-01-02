"""image/claude/sessions.py with the real Claude Code, talking to a scripted stand-in for Anthropic's API.

    pip install claude-agent-sdk aiohttp
    python3 -m unittest tests.test_sessions

Nothing is sent to Anthropic, and no sign-in is needed. Your own Claude Code settings aren't touched."""

import asyncio
import glob
import json
import os
import re
import shutil
import sys
import tempfile
import unittest

try:
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "image", "claude"))
    import sessions
except ImportError:
    raise unittest.SkipTest("needs claude-agent-sdk and aiohttp")

from qubane.llm import is_message
from tests.claude_rules import envelope

SHELL = {"name": "shell", "description": "Run a command", "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}
WEB = {"name": "WebSearch", "description": "Qubane's own search", "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}}}


PIXEL = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


def last_text(body):
    """Everything the user's side added since the model's last reply, without Claude Code's own notes."""
    turns, parts = body["messages"], []
    start = max([i for i, m in enumerate(turns) if m["role"] == "assistant"], default=-1) + 1
    for m in turns[start:]:
        if m["role"] == "user":
            c = m["content"]
            parts += [c] if isinstance(c, str) else [b.get("text", "") if b["type"] == "text" else "RESULT " + sessions.result_text(b)
                                                     for b in c if b["type"] in ("text", "tool_result")]
    return re.sub(r"<system-reminder>.*?</system-reminder>", "", "\n".join(parts), flags=re.S).strip()


class OtherModels(unittest.TestCase):
    def test_what_another_model_did(self):
        user, said = lambda t: {"role": "user", "content": [{"type": "text", "text": t}]}, lambda t: {"role": "assistant", "content": [{"type": "text", "text": t}]}
        turns = [user("a"), said("GPT's answer"), user("b")]
        self.assertTrue(sessions.answered_elsewhere(turns, 1, True))  # it failed here, and another one answered
        self.assertFalse(sessions.answered_elsewhere(turns, 1, False))  # that was its own reply
        self.assertTrue(sessions.answered_elsewhere([user("a"), said("own"), user("b"), said("GPT's"), user("c")], 1, False))
        self.assertFalse(sessions.answered_elsewhere([user("a"), said("(no reply)"), user("b")], 1, True))


class FakeAnthropic:
    def __init__(self):
        self.requests, self.fail, self.dropped, self.delay = [], [], False, 0
        self.plan = []  # what the model is to do next, whatever it's told

    async def handle(self, request):
        body = await request.json()
        self.requests.append(body)
        text = self.plan.pop(0) if self.plan and body.get("stream") else last_text(body)
        await asyncio.sleep(self.delay)
        if self.fail:
            status = self.fail.pop(0)
            return web.json_response({"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}, status=status)
        if not body.get("stream"):
            return web.json_response({"id": "msg_n", "type": "message", "role": "assistant", "model": body["model"], "content": [{"type": "text", "text": "You said: " + text}],
                                      "stop_reason": "end_turn", "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 5}})
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)

        async def send(kind, **data):
            await resp.write(("event: %s\ndata: %s\n\n" % (kind, json.dumps(dict(data, type=kind)))).encode())
        await send("message_start", message={"id": "msg_" + os.urandom(6).hex(), "type": "message", "role": "assistant", "model": body["model"], "content": [], "stop_reason": None,
                                             "stop_sequence": None, "usage": {"input_tokens": 100, "output_tokens": 1}})
        try:
            if text.startswith("RUN "):
                calls = [c for c in text[4:].split(" AND ")]
                for i, command in enumerate(calls):
                    await send("content_block_start", index=i, content_block={"type": "tool_use", "id": "toolu_" + os.urandom(6).hex(), "name": "mcp__work__shell", "input": {}})
                    await send("content_block_delta", index=i, delta={"type": "input_json_delta", "partial_json": json.dumps({"command": command})})
                    await send("content_block_stop", index=i)
                stop = "tool_use"
            elif text in ("BADCALL", "SLOWCALL"):
                await send("content_block_start", index=0, content_block={"type": "tool_use", "id": "toolu_" + os.urandom(6).hex(), "name": "mcp__work__shell", "input": {}})
                for piece in ['{"wrong', '": 1}'] if text == "BADCALL" else ['{"command": "'] + ["x"] * 200 + ['"}']:
                    await send("content_block_delta", index=0, delta={"type": "input_json_delta", "partial_json": piece})
                    await asyncio.sleep(0 if text == "BADCALL" else 0.05)
                await send("content_block_stop", index=0)
                stop = "tool_use"
            elif text == "UPDATE":
                await send("content_block_start", index=0, content_block={"type": "thinking", "thinking": "", "signature": ""})
                await send("content_block_delta", index=0, delta={"type": "thinking_delta", "thinking": "Found it."})
                await send("content_block_delta", index=0, delta={"type": "signature_delta", "signature": envelope(b"narration")})
                await send("content_block_stop", index=0)
                await send("content_block_start", index=1, content_block={"type": "tool_use", "id": "toolu_" + os.urandom(6).hex(), "name": "mcp__work__shell", "input": {}})
                await send("content_block_delta", index=1, delta={"type": "input_json_delta", "partial_json": '{"command": "ls"}'})
                await send("content_block_stop", index=1)
                stop = "tool_use"
            elif text == "REFUSE":
                await send("message_delta", delta={"stop_reason": "refusal", "stop_sequence": None, "stop_details": {"type": "refusal", "category": "cyber", "explanation": None}}, usage={"output_tokens": 1})
                await send("message_stop")
                return resp
            elif text == "DROP" and not self.dropped:
                self.dropped = True
                await send("content_block_start", index=0, content_block={"type": "text", "text": ""})
                await send("content_block_delta", index=0, delta={"type": "text_delta", "text": "partial "})
                request.transport.close()
                return resp
            else:
                await send("content_block_start", index=0, content_block={"type": "text", "text": ""})
                for word in (["slow "] * 200 if text == "SLOW" else ["You said: " + text]):
                    await send("content_block_delta", index=0, delta={"type": "text_delta", "text": word})
                    await asyncio.sleep(0.05 if text == "SLOW" else 0)
                await send("content_block_stop", index=0)
                stop = "end_turn"
            await send("message_delta", delta={"stop_reason": stop, "stop_sequence": None}, usage={"output_tokens": 5})
            await send("message_stop")
        except (ConnectionResetError, ConnectionError):
            pass
        return resp



class Chats(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.api = FakeAnthropic()
        app = web.Application(client_max_size=1 << 28)
        app.router.add_post("/v1/messages", self.api.handle)
        app.router.add_route("*", "/{tail:.*}", lambda r: web.json_response({}, status=404))
        self.server = TestServer(app)
        await self.server.start_server()
        self.dir = tempfile.mkdtemp()
        os.environ["CLAUDE_CONFIG_DIR"] = self.dir + "/claude"
        await self.begin()

    async def begin(self):
        self.home = sessions.Sessions(self.dir, {
            "ANTHROPIC_BASE_URL": str(self.server.make_url("")).rstrip("/"), "ANTHROPIC_API_KEY": "test", "CLAUDE_CONFIG_DIR": self.dir + "/claude",
            "CLAUDE_CODE_MAX_RETRIES": "0", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "HTTPS_PROXY": "", "HTTP_PROXY": "", "NO_PROXY": "*"})
        self.client = TestClient(TestServer(sessions.make_app(self.home)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.server.close()

    async def test_which_models_it_has(self):
        """Without asking a model anything."""
        found = {m["value"]: m for m in (await (await self.client.get("/models")).json())["models"]}
        self.assertLessEqual({"default", "opus", "sonnet", "haiku"}, set(found))
        for m in found.values():
            self.assertRegex(m["resolvedModel"], r"^claude-[a-z]+-\d")
        self.assertIn("high", found["opus"]["supportedEffortLevels"])
        self.assertEqual(self.api.requests, [])

    async def ask(self, messages, tools=(SHELL,), system="THE PROMPT: folders are live.", wrong=None, sid="chat-1", what="chat", effort="high", model="claude-opus-5-6"):
        """Returns the reply as one message, or the error when there should be one."""
        self.api.requests.clear()
        messages = [{"role": "user", "content": messages}] if isinstance(messages, str) else messages
        r = await self.client.post("/v1/messages", headers={"x-session": sid, "x-qubane": what}, json={
            "model": model, "max_tokens": 1000, "messages": messages, "system": system, "tools": list(tools), "output_config": {"effort": effort}})
        if "event-stream" not in r.headers["content-type"]:
            return await r.json()
        content, stop, problem, over = [], None, None, False
        self.raw = await r.text()
        for line in self.raw.splitlines():
            e = json.loads(line[6:]) if line.startswith("data: ") else {}
            if e.get("type") == "content_block_start":
                content.append(dict(e["content_block"], json=""))
            elif e.get("type") == "content_block_delta":
                for name, into in (("text", "text"), ("thinking", "thinking"), ("partial_json", "json"), ("signature", "signature")):
                    if name in e["delta"]:
                        content[e["index"]][into] = content[e["index"]].get(into, "") + e["delta"][name]
            elif e.get("type") == "message_delta":
                stop = e["delta"]["stop_reason"]
            elif e.get("type") == "error":
                problem = e["error"]
            over = over or e.get("type") == "message_stop"
        self.assertEqual(over, problem is None)
        self.assertEqual((problem or {}).get("type"), wrong, problem)
        whole = [b for b in content if b["type"] != "tool_use" or b["json"].endswith("}")]  # Qubane leaves out half a call too
        content = [{"type": "tool_use", "id": b["id"], "name": b["name"], "input": json.loads(b["json"])} if b["type"] == "tool_use" else {k: v for k, v in b.items() if k != "json"} for b in whole]
        return problem or {"content": content, "stop_reason": stop}

    def sent(self):
        """The request for this conversation that reached the API."""
        return self.api.requests[-1]

    # ---------------------------------------------------------------- the conversation

    async def test_prompt_and_tools(self):
        r = await self.ask("hello", tools=[SHELL, WEB])
        self.assertIn("You said: hello", r["content"][0]["text"])
        system = json.dumps(self.sent()["system"])
        self.assertIn("THE PROMPT: folders are live.", system)
        self.assertEqual(sorted(t["name"] for t in self.sent()["tools"]), ["mcp__work__WebSearch", "mcp__work__shell"])

    async def test_no_tools_is_still_a_conversation(self):
        a = await self.ask("first", tools=[])
        self.assertEqual(self.sent().get("tools") or [], [])  # above all, not this computer's web tools
        await self.ask([{"role": "user", "content": "first"}, {"role": "assistant", "content": a["content"]}, {"role": "user", "content": "second"}], tools=[])
        self.assertEqual(len(self.home.sessions), 1)
        self.assertIn("first", json.dumps(self.sent()["messages"]))

    async def test_changed_prompt_or_tool_description_is_noticed(self):
        a = await self.ask("one")
        history = [{"role": "user", "content": "one"}, {"role": "assistant", "content": a["content"]}, {"role": "user", "content": "two"}]
        b = await self.ask(history, system="NEW PROMPT", tools=[dict(SHELL, description="Run it, in a container")])
        self.assertIn("NEW PROMPT", json.dumps(self.sent()["system"]))
        self.assertIn("Run it, in a container", json.dumps(self.sent()["tools"]))
        self.assertIn("You said: one", json.dumps(self.sent()["messages"]))  # the same conversation, exactly
        self.assertNotIn("connection to this conversation was restarted", json.dumps(self.sent()["messages"]))
        self.assertIn("two", b["content"][0]["text"])

    async def test_tools(self):
        r = await self.ask("RUN ls AND pwd")
        self.assertEqual([(b["name"], b["input"]) for b in r["content"]], [("shell", {"command": "ls"}), ("shell", {"command": "pwd"})])
        self.assertEqual(r["stop_reason"], "tool_use")
        r2 = await self.ask([{"role": "user", "content": "RUN ls AND pwd"}, {"role": "assistant", "content": r["content"]},
                             {"role": "user", "content": [{"type": "tool_result", "tool_use_id": b["id"], "content": "out%d" % i} for i, b in enumerate(r["content"])]}])
        self.assertIn("RESULT out0", r2["content"][0]["text"])
        self.assertIn("RESULT out1", r2["content"][0]["text"])

    # ---------------------------------------------------------------- compaction

    async def test_compaction_only_by_header(self):
        a = await self.ask("Please summarize our conversation")
        history = [{"role": "user", "content": "Please summarize our conversation"}, {"role": "assistant", "content": a["content"]}, {"role": "user", "content": "SUMMARY NOW"}]
        b = await self.ask(history, what="summary")
        self.assertIn("SUMMARY NOW", b["content"][0]["text"])
        self.assertIn("You said: Please summarize", json.dumps(self.sent()["messages"]))

    # ---------------------------------------------------------------- errors

    async def test_error_is_an_error_and_can_be_retried(self):
        self.api.fail = [529]
        r = await self.ask("hello", wrong="overloaded_error")
        self.assertEqual(r["type"], "overloaded_error")
        r = await self.ask("hello")  # exactly the same request again
        self.assertIn("You said: hello", r["content"][0]["text"])

    async def test_a_message_between_two_steps(self):
        self.api.plan = ["UPDATE"]
        r = await self.ask("Go")
        self.assertEqual([b["type"] for b in r["content"]], ["thinking", "tool_use"])
        found = re.findall(r'"signature": "(.+?)"', self.raw)
        self.assertEqual((r["content"][0]["thinking"], [is_message(s) for s in found]), ("Found it.", [True]))

    async def test_a_deleted_chat(self):
        await self.ask("hello", sid="qubane-a")
        await self.ask("hello", sid="qubane-b")
        self.assertEqual((await (await self.client.get("/chats")).json())["chats"], ["qubane-a", "qubane-b"])
        kept = {k[:-13]: v["cc_session"] for k, v in self.home.saved.items()}
        used = (await (await self.client.post("/forget", json={"chats": ["qubane-a"]})).json())["used"]
        self.assertEqual(set(used), {kept["qubane-b"]})
        with open(self.dir + "/work/sessions.json") as f:
            self.assertEqual([k[:-13] for k in json.load(f)], ["qubane-b"])
        self.assertIn("You said: again", (await self.ask("again", sid="qubane-b"))["content"][0]["text"])

    async def test_a_refusal(self):
        """Claude Code says it in a text of its own, with hints for its own window. That isn't a reply."""
        r = await self.ask("REFUSE", wrong="refusal")
        self.assertIn("safeguards flagged this message", r["message"])
        self.assertNotIn("content_block_start", self.raw)
        r = await self.ask([{"role": "user", "content": "REFUSE"}, {"role": "assistant", "content": "[No reply.]"}, {"role": "user", "content": "hello"}])
        self.assertIn("hello", r["content"][0]["text"])

    async def test_error_after_tool_results_can_be_retried(self):
        r = await self.ask("RUN ls")
        history = [{"role": "user", "content": "RUN ls"}, {"role": "assistant", "content": r["content"]},
                   {"role": "user", "content": [{"type": "tool_result", "tool_use_id": r["content"][0]["id"], "content": "file.txt"}]}]
        self.api.fail = [529]
        await self.ask(history, wrong="overloaded_error")
        r = await self.ask(history)
        self.assertIn("Continue from where it stopped", r["content"][0]["text"])
        self.assertIn("file.txt", json.dumps(self.sent()["messages"]))
        self.assertNotIn("connection to this conversation was restarted", json.dumps(self.sent()["messages"]))

    async def test_same_request_twice_replays_a_good_reply(self):
        a = await self.ask("hello")
        self.assertEqual((await self.ask("hello"))["content"], a["content"])
        self.assertEqual(self.api.requests, [])

    # ---------------------------------------------------------------- stopping

    async def stop(self, sid="chat-1"):
        r = await self.client.post("/interrupt", headers={"x-session": sid})
        return (await r.json())["stopped"]

    async def test_stop_while_writing(self):
        task = asyncio.create_task(self.ask("SLOW"))
        await asyncio.sleep(4)
        self.assertEqual(await self.stop("chat-2"), 0)  # another chat isn't affected
        self.assertEqual(await self.stop("chat"), 0)    # nor is an ID that only starts the same
        self.assertEqual(await self.stop(), 1)
        a = await asyncio.wait_for(task, 5)
        words = a["content"][0]["text"].count("slow")
        self.assertTrue(0 < words < 190, words)
        self.assertEqual(await self.stop(), 0)
        b = await self.ask([{"role": "user", "content": "SLOW"}, {"role": "assistant", "content": a["content"]}, {"role": "user", "content": "go on"}])
        self.assertIn("go on", b["content"][0]["text"])
        self.assertNotIn("connection to this conversation was restarted", json.dumps(self.sent()["messages"]))

    async def test_stop_during_a_tool_call(self):
        r = await self.ask("RUN sleep")
        self.assertEqual(await self.stop(), 1)
        b = await self.ask([{"role": "user", "content": "RUN sleep"}, {"role": "assistant", "content": r["content"]},
                            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": r["content"][0]["id"], "content": "STOPPED BY OWNER", "is_error": True},
                                                         {"type": "text", "text": "do something else"}]}])
        self.assertIn("STOPPED BY OWNER", b["content"][0]["text"])
        self.assertIn("do something else", b["content"][0]["text"])

    # ---------------------------------------------------------------- found by the review

    def after(self, first, reply, *new):
        """The history from Qubane: a message, the reply to it, and what comes next."""
        return [{"role": "user", "content": first}, {"role": "assistant", "content": reply["content"]}, {"role": "user", "content": new[0] if isinstance(new[0], str) else list(new)}]

    def result(self, reply, content, n=0):
        return {"type": "tool_result", "tool_use_id": [b for b in reply["content"] if b["type"] == "tool_use"][n]["id"], "content": content}

    def everything_sent(self):
        return json.dumps(self.sent()["messages"])

    async def test_file_names_in_a_message_stay_text(self):
        secret = self.dir + "/secret.txt"
        with open(secret, "w") as f:
            f.write("TOP SECRET")
        await self.ask("look at @%s please" % secret)
        self.assertNotIn("TOP SECRET", json.dumps(self.api.requests))
        self.assertIn("@" + secret, self.everything_sent())

    async def test_slash_is_not_a_command(self):
        a = await self.ask("remember 42")
        for text in ("/clear", "/cost", "  /compact now"):
            b = await self.ask(self.after("remember 42", a, text))
            self.assertIn(text.strip(), b["content"][0]["text"])
            self.assertIn("remember 42", self.everything_sent())

    async def test_large_results_arrive_whole(self):
        r = await self.ask("RUN big")
        await self.ask(self.after("RUN big", r, self.result(r, "START" + "word " * 37000 + "THE END")))
        self.assertIn("word THE END", self.everything_sent())

    async def test_cut_off_reply_is_an_error(self):
        await self.ask("DROP", wrong="api_error")
        self.assertIn("DROP", (await self.ask("DROP"))["content"][0]["text"])

    async def test_call_with_wrong_input(self):
        """The model hears at once that its input was wrong, and goes on by itself."""
        r = await self.ask("BADCALL")  # quickly: what it says next is in the same reply, and nothing is left to run
        self.assertEqual((r["content"][0]["input"], r["stop_reason"]), ({"wrong": 1}, "end_turn"))
        self.assertIn("validation error", r["content"][1]["text"])
        late = await asyncio.wait_for(self.ask(self.after("BADCALL", r, self.result(r, "answered anyway"))), 10)
        self.assertIn("answered anyway", late["content"][0]["text"])

    async def test_call_with_wrong_input_slowly(self):
        for wait in (0.2, 3):  # Qubane answers before or after the model has gone on
            sid, self.api.delay = "slow-%s" % wait, 1
            r = await self.ask("BADCALL", sid=sid)
            self.assertEqual((len(r["content"]), r["stop_reason"]), (1, "tool_use"))
            await asyncio.sleep(wait)
            history = self.after("BADCALL", r, self.result(r, "wrong input"))
            b = await asyncio.wait_for(self.ask(history, sid=sid), 10)
            self.assertIn("validation error", b["content"][0]["text"])
            c = await self.ask(history + [{"role": "assistant", "content": b["content"]}, {"role": "user", "content": "next"}], sid=sid)
            self.assertIn("next", c["content"][0]["text"])

    async def test_stop_before_the_session_is_up(self):
        for wait in (0, 0.05, 0.3, 0.8):
            sid = "early-%s" % wait
            task = asyncio.create_task(self.ask("SLOW", sid=sid))
            await asyncio.sleep(wait)
            await self.stop(sid)
            a = await asyncio.wait_for(task, 9)
            self.assertLess("".join(b["text"] for b in a["content"]).count("slow"), 190)
            b = await self.ask(self.after("SLOW", a, "and now?"), sid=sid)
            self.assertIn("and now?", b["content"][0]["text"])
            self.assertIn("SLOW", self.everything_sent())  # the stopped message is still part of the chat

    async def test_try_again_after_a_stop(self):
        task = asyncio.create_task(self.ask("SLOW"))
        await asyncio.sleep(3)
        await self.stop()
        await task
        self.assertIn("You said:", (await self.ask("SLOW"))["content"][0]["text"])  # asked again, not the cut-off reply

    async def test_stop_while_a_call_is_written(self):
        task = asyncio.create_task(self.ask("SLOWCALL"))
        await asyncio.sleep(4)
        self.assertEqual(await self.stop(), 1)
        self.assertEqual((await task)["content"], [])  # half a call is never handed out

    async def test_stop_right_after_results(self):
        r = await self.ask("RUN a AND b")
        history = self.after("RUN a AND b", r, self.result(r, "ONE", 0), self.result(r, "TWO", 1))
        task = asyncio.create_task(self.ask(history))
        await asyncio.sleep(0.01)
        await self.stop()
        a = await task
        await self.ask(history[:2] + [{"role": "user", "content": history[2]["content"] + [{"type": "text", "text": "go on"}]}])
        self.assertIn("ONE", self.everything_sent())
        self.assertIn("TWO", self.everything_sent())
        self.assertIsNotNone(a)

    async def test_only_a_result_after_a_restart(self):
        r = await self.ask("RUN ask-for-folder")
        await self.client.close()
        await self.begin()
        await self.ask(self.after("RUN ask-for-folder", r, self.result(r, [{"type": "text", "text": "APPROVED"}, {
            "type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PIXEL}}])))
        self.assertIn("APPROVED", self.everything_sent())
        self.assertNotIn("connection to this conversation was restarted", self.everything_sent())
        self.assertIn(PIXEL[:20], self.everything_sent())

    # ---------------------------------------------------------------- a restart in the middle of a turn

    async def restart(self, how):
        """"clean": stopped with time to close its sessions. "hard": killed at once."""
        await asyncio.sleep(0.4)
        state = self.dir + "/work/sessions.json"
        if how != "clean":
            shutil.copytree(self.dir + "/claude", self.dir + "/then")
            with open(state) as f:
                saved = json.load(f)
        await self.client.close()
        if how != "clean":
            shutil.rmtree(self.dir + "/claude")
            shutil.move(self.dir + "/then", self.dir + "/claude")
            with open(state, "w") as f:
                json.dump(saved, f)
        await self.begin()

    def whole(self):
        """What the model was sent, without Claude Code's own notes: (role, kind, text) for each block."""
        out = []
        for m in self.sent()["messages"]:
            for b in [{"type": "text", "text": m["content"]}] if isinstance(m["content"], str) else m["content"]:
                text = b.get("text", "") if b["type"] == "text" else json.dumps(b["input"]) if b["type"] == "tool_use" else sessions.result_text(b) if b["type"] == "tool_result" else ""
                if m["role"] != "system" and "<system-reminder>" not in text and not text.startswith("# Environment"):
                    out.append((m["role"], b["type"], text))
        return out

    async def working(self, steps=3, sid="chat-1"):
        """A chat in the middle of a long turn, with a call open."""
        self.api.plan[:] = ["RUN step%d" % n for n in range(1, steps + 1)]
        history = [{"role": "user", "content": "do it all"}]
        for n in range(1, steps + 1):
            r = await self.ask(history, sid=sid)
            history.append({"role": "assistant", "content": r["content"]})
            if n < steps:
                history.append({"role": "user", "content": [self.result(r, "out%d" % n)]})
        self.steps = [("user", "text", "do it all")] + [x for n in range(1, steps + 1) for x in (("assistant", "tool_use", '{"command": "step%d"}' % n), ("user", "tool_result", "out%d" % n))]
        return history, r

    async def test_restart_while_a_tool_runs(self):
        for how in ("clean", "hard"):
            with self.subTest(how=how):
                sid = how
                history, r = await self.working(sid=sid)
                await self.restart(how)
                self.api.plan[:] = ["RUN step4"]
                history.append({"role": "user", "content": [self.result(r, "out3")]})
                r = await self.ask(history, sid=sid)
                self.assertEqual(self.whole(), self.steps)  # as if nothing had happened
                self.assertEqual([b["type"] for b in r["content"]], ["tool_use"])
                history += [{"role": "assistant", "content": r["content"]}, {"role": "user", "content": [self.result(r, "out4")]}]
                await self.restart(how)  # once more, in the same turn
                r = await self.ask(history, sid=sid)
                self.assertEqual(self.whole(), self.steps + [("assistant", "tool_use", '{"command": "step4"}'), ("user", "tool_result", "out4")])
                end = history + [{"role": "assistant", "content": r["content"]}]
                r = await self.ask(end + [{"role": "user", "content": "next"}], sid=sid)
                self.assertEqual(self.whole()[-1], ("user", "text", "next"))
                r = await self.ask(end + [{"role": "user", "content": "other"}], sid=sid)  # undo still works
                self.assertNotIn("next", [t for _, _, t in self.whole()])
                self.assertEqual((self.whole()[-1][2], len(self.whole())), ("other", 11))

    async def test_restart_while_the_model_writes(self):
        for how in ("clean", "hard"):
            for after in ("retry", "continue"):
                with self.subTest(how=how, after=after):
                    sid = "%s-%s" % (how, after)
                    history, r = await self.working(sid=sid)
                    history.append({"role": "user", "content": [self.result(r, "out3")]})
                    self.api.plan[:] = ["SLOW"]
                    lost = asyncio.create_task(self.ask(history, sid=sid))
                    await asyncio.sleep(1)
                    await self.restart(how)
                    lost.cancel()
                    await asyncio.gather(lost, return_exceptions=True)
                    if after == "retry":  # Qubane sends the same request again
                        await self.ask(history, sid=sid)
                        self.assertEqual(self.whole(), self.steps)
                    else:  # Qubane kept what it had, and the user goes on
                        r = await self.ask(history + [{"role": "assistant", "content": [{"type": "text", "text": "I was just"}]}, {"role": "user", "content": "please go on"}], sid=sid)
                        self.assertEqual(self.whole()[:7], self.steps)
                        self.assertEqual(self.whole()[-1][2], "please go on")
                        self.assertNotIn("connection to this conversation was restarted", self.everything_sent())

    async def test_restart_with_several_calls_open(self):
        self.api.plan[:] = ["RUN one AND two"]
        r = await self.ask("both")
        await self.restart("hard")
        first = dict(self.result(r, "failed", 0), is_error=True)
        second = self.result(r, [{"type": "text", "text": "a picture"}, {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PIXEL}}], 1)
        await self.ask(self.after("both", r, first, second, {"type": "text", "text": "typed meanwhile"}))
        self.assertEqual(self.whole(), [("user", "text", "both"), ("assistant", "tool_use", '{"command": "one"}'), ("assistant", "tool_use", '{"command": "two"}'),
                                        ("user", "tool_result", "failed"), ("user", "tool_result", "a picture"), ("user", "text", "typed meanwhile")])
        given = [b for m in self.sent()["messages"] if isinstance(m["content"], list) for b in m["content"] if b["type"] == "tool_result"]
        self.assertTrue(given[0]["is_error"] and not given[1].get("is_error") and PIXEL in json.dumps(given[1]))

    async def test_restart_is_only_picked_up_when_it_fits(self):
        for what in ("edited", "no file"):
            with self.subTest(what=what):
                history, r = await self.working(sid=what)
                await self.restart("hard")
                history.append({"role": "user", "content": [self.result(r, "out3")]})
                if what == "edited":
                    history[0] = {"role": "user", "content": "do it all"}
                    history[2]["content"].append({"type": "text", "text": "something else"})
                else:
                    for p in glob.glob(self.dir + "/claude/projects/*/*.jsonl"):
                        os.remove(p)
                r = await self.ask(history, sid=what)
                self.assertIn("connection to this conversation was restarted", self.everything_sent())
                self.assertIn("out3", self.everything_sent())

    async def test_retry_with_other_tools(self):
        self.api.fail = [529]
        await self.ask("hello", wrong="overloaded_error")
        await self.ask("hello", tools=[SHELL, WEB])
        self.assertEqual(len(self.sent()["tools"]), 2)

    async def test_stop_a_summary(self):
        a = await self.ask("one")
        task = asyncio.create_task(self.ask(self.after("one", a, "SLOW"), what="summary"))
        await asyncio.sleep(4)
        self.assertEqual(await self.stop(), 1)
        self.assertLess((await task)["content"][0]["text"].count("slow"), 190)
        self.assertIn("two", (await self.ask(self.after("one", a, "two")))["content"][0]["text"])

    async def test_new_message_without_a_stop(self):
        task = asyncio.create_task(self.ask("SLOW"))
        await asyncio.sleep(3)
        b = await asyncio.wait_for(self.ask([{"role": "user", "content": "SLOW"}, {"role": "assistant", "content": "slow"}, {"role": "user", "content": "enough"}]), 8)
        self.assertIn("enough", b["content"][0]["text"])
        await asyncio.wait_for(task, 1)  # the older reply ends too

    async def test_going_back_with_another_picture(self):
        """The app takes a message back and sends it with the same words and another picture. The old one has to go."""
        other = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="

        def look(data):
            return {"role": "user", "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}, {"type": "text", "text": "Look"}]}
        a = await self.ask("Hi")
        start = [{"role": "user", "content": "Hi"}, {"role": "assistant", "content": a["content"]}]
        await self.ask(start + [look(PIXEL)])
        self.assertIn(PIXEL[60:90], self.everything_sent())
        await self.ask(start + [look(other)])
        self.assertTrue(other[60:90] in self.everything_sent() and PIXEL[60:90] not in self.everything_sent())

    # ---------------------------------------------------------------- restarts, logs, effort

    async def test_result_and_message_after_a_restart(self):
        r = await self.ask("RUN ask-for-folder")
        await self.client.close()
        await self.begin()
        await self.ask([{"role": "user", "content": "RUN ask-for-folder"}, {"role": "assistant", "content": r["content"]},
                            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": r["content"][0]["id"], "content": "FOLDER APPROVED"}, {"type": "text", "text": "and hurry"}]}])
        self.assertIn("FOLDER APPROVED", json.dumps(self.sent()["messages"]))
        self.assertIn("and hurry", self.everything_sent())

    async def test_result_and_message_when_the_session_is_gone(self):
        r = await self.ask("RUN ask-for-folder")
        await self.client.close()
        os.remove(self.dir + "/work/sessions.json")
        await self.begin()
        await self.ask([{"role": "user", "content": "RUN ask-for-folder"}, {"role": "assistant", "content": r["content"]},
                        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": r["content"][0]["id"], "content": "FOLDER APPROVED"}, {"type": "text", "text": "and hurry"}]}])
        self.assertIn("FOLDER APPROVED", json.dumps(self.sent()["messages"]))

    async def test_transcripts_are_kept(self):
        await self.ask("remember me")
        await self.home.reap_once(float("inf"))
        self.assertEqual(self.home.sessions, {})
        old = glob.glob(self.dir + "/claude/projects/*/*.jsonl")
        self.assertTrue(old)
        os.utime(old[0], (1e9, 1e9))  # as if from long ago
        await self.ask("another chat", sid="chat-9")
        await asyncio.sleep(8)  # when Claude Code's cleanup is on, it runs within about 5 seconds
        self.assertTrue(os.path.exists(old[0]))

    async def test_effort(self):
        a = await self.ask("one", effort="xhigh")
        self.assertEqual(self.sent()["output_config"]["effort"], "xhigh")
        await self.ask(self.after("one", a, "two"), effort="max")
        self.assertEqual(self.sent()["output_config"]["effort"], "max")
        self.assertIn("You said: one", self.everything_sent())
        self.assertNotIn("connection to this conversation was restarted", self.everything_sent())

    async def test_another_model(self):
        a = await self.ask("one")
        await self.ask(self.after("one", a, "two"), model="claude-sonnet-5-6")
        self.assertEqual(self.sent()["model"], "claude-sonnet-5-6")
        self.assertIn("You said: one", self.everything_sent())

    async def test_a_question(self):
        r = await self.ask("What is it?", system="Be brief.", what="question", tools=())
        self.assertIn("What is it?", r["content"][0]["text"])
        self.assertIn("Be brief.", json.dumps(self.sent()["system"]))
        self.assertEqual((self.sent().get("tools") or [], self.home.sessions), ([], {}))
        self.api.fail = [529]
        r = await self.ask("What is it?", what="question")
        self.assertEqual(r["type"], "error")

    async def test_after_a_summary(self):
        """The chat starts over with it. The session from before doesn't wait for long any more, and a chat that goes back finds it."""
        a = await self.ask("one")
        await self.ask(self.after("one", a, "SUMMARY NOW"), what="summary")
        await self.ask("The summary: it was one.")
        self.assertNotIn("You said: one", self.everything_sent())
        self.assertEqual([s.moved_on for s in self.home.sessions.values()], [True, False])
        await self.ask(self.after("one", a, "two"))
        self.assertIn("You said: one", self.everything_sent())
        self.assertNotIn("connection to this conversation was restarted", self.everything_sent())

    async def test_a_long_conversation_starts_over_with_less(self):
        turns = [{"role": "user", "content": [{"type": "text", "text": "first"}]}, {"role": "assistant", "content": [{"type": "tool_use", "id": "a", "name": "shell", "input": {"command": "x"}}]},
                 {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "y" * 50000}]}, {"role": "assistant", "content": [{"type": "text", "text": "last"}]}]
        text, short, cut = sessions.transcript(turns, 10 ** 6)
        self.assertEqual((len(text) > 50000, short, cut), (True, 0, 0))
        text, short, cut = sessions.transcript(turns, 30000)
        self.assertTrue(len(text) <= 30000 and short > 20000 and cut == 0 and "first" in text and text.endswith("last"), len(text))
        text, short, cut = sessions.transcript(turns + [{"role": "user", "content": [{"type": "text", "text": "z" * 40000}]}], 30000)
        self.assertTrue(cut > 0 and text.startswith("[earlier part left out]") and text.endswith("zzz"))


if __name__ == "__main__":
    unittest.main()
