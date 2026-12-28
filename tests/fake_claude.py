"""A stand-in for Claude, for tests: an HTTP server that answers like Anthropic's API, and like image/claude/sessions.py, from a script.

A script is a list of replies. A reply is a list of blocks: ("think", text), ("text", text), ("tool", name, input),
or one of ("error", status, type, message), ("cut",) to drop the connection, ("wait", seconds).
others has scripts for subagents, by a word in their task. Their requests are in theirs, not in requests."""

import collections
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeClaude:
    def __init__(self, port=0, pace=0.0):
        self.script, self.requests, self.stops, self.titles, self.pace, self.usage = [], [], [], [], pace, {"input_tokens": 1000}
        self.lock, self.stopped, self.others, self.theirs = threading.Lock(), collections.defaultdict(threading.Event), {}, []
        self.pages, self.reads = [], []  # answers about web pages, and what was asked: (name of the model, system, text)
        self.models = ["claude-opus-5-6", "claude-sonnet-5-6"]
        self.plan = None     # the limits of your plan
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def json(self, status, data):
                raw = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path.endswith("/usage"):
                    return self.json(200, fake.plan) if fake.plan else self.json(404, {"type": "error", "error": {"type": "not_found_error", "message": "no"}})
                self.json(200, {"data": [{"id": m, "display_name": "Claude %s %s.%s" % (m.split("-")[1].title(), *m.split("-")[2:4])} for m in fake.models]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                chat = self.headers.get("x-session") or self.headers.get("x-claude-code-session-id")
                if self.path.endswith("/interrupt"):
                    fake.stops.append(chat)
                    fake.stopped[chat].set()
                    return self.json(200, {"stopped": 1})
                if not body.get("tools") and self.headers.get("x-qubane") not in ("chat", "summary") and "title" in json.dumps(body.get("system", "")).lower():
                    fake.titles.append(body)
                    text = "A fitting title"
                    if not body.get("stream"):
                        return self.json(200, {"id": "m", "type": "message", "role": "assistant", "model": body["model"], "content": [{"type": "text", "text": text}],
                                               "stop_reason": "end_turn", "stop_sequence": None, "usage": {"input_tokens": 5, "output_tokens": 5}})
                    return self.stream(body, [("text", text)])
                if "You read one web page" in json.dumps(body.get("system", "")):
                    fake.reads.append((body["model"], body["system"], body["messages"][0]["content"]))
                    answer = fake.pages.pop(0) if fake.pages else "It costs 42 euros."
                    if answer is None:
                        return self.json(502, {"type": "error", "error": {"type": "api_error", "message": "Claude Code failed: no"}})
                    if body.get("stream"):  # Claude Code asks it like this
                        return self.stream(body, [("text", answer)])
                    return self.json(200, {"type": "message", "role": "assistant", "content": [{"type": "text", "text": answer}], "stop_reason": "end_turn", "usage": {"input_tokens": 9000, "output_tokens": 20}})
                first = json.dumps(body["messages"][0]) if "You are a subagent" in json.dumps(body.get("system", "")) else ""
                script, seen = next(((s, fake.theirs) for word, s in fake.others.items() if word in first), (fake.script, fake.requests))
                with fake.lock:
                    seen.append({"body": body, "headers": {k.lower(): v for k, v in self.headers.items()}})
                    reply = script.pop(0) if script else [("text", "Done.")]
                fake.stopped[chat].clear()
                if reply and reply[0][0] == "error":
                    return self.json(reply[0][1], {"type": "error", "error": {"type": reply[0][2], "message": reply[0][3]}})
                self.stream(body, reply, seen)

            def send(self, kind, **data):
                self.wfile.write(("event: %s\ndata: %s\n\n" % (kind, json.dumps(dict(data, type=kind)))).encode())
                self.wfile.flush()

            def stream(self, body, reply, seen=None):
                stopped = fake.stopped[self.headers.get("x-session") or self.headers.get("x-claude-code-session-id")]
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("connection", "close")
                self.end_headers()
                self.close_connection = True
                prefix = "mcp__work__" if any(t["name"].startswith("mcp__work__") for t in body.get("tools") or []) else ""
                try:
                    self.send("message_start", message={"id": "msg_%d_%d" % (len(fake.requests), len(fake.titles)), "type": "message", "role": "assistant", "model": body["model"], "content": [], "stop_reason": None,
                                                        "stop_sequence": None, "usage": dict(fake.usage, output_tokens=1)})
                    n, stop = 0, "end_turn"
                    for block in reply:
                        if block[0] == "wait":
                            stopped.wait(block[1])
                            continue
                        if block[0] == "error-in-reply":
                            return self.send("error", error={"type": "api_error", "message": block[1]})
                        if block[0] == "cut":
                            self.connection.close()
                            return
                        if block[0] == "tool":
                            stop = "tool_use"
                            self.send("content_block_start", index=n, content_block={"type": "tool_use", "id": "toolu_%s_%d" % (len(fake.requests) if seen is not fake.theirs else "s%d" % len(fake.theirs), n), "name": prefix + block[1], "input": {}})
                            raw = json.dumps(block[2])
                            pieces, delta = [raw[i:i + 40] for i in range(0, len(raw), 40)], lambda p: {"type": "input_json_delta", "partial_json": p}
                        elif block[0] == "think":
                            self.send("content_block_start", index=n, content_block={"type": "thinking", "thinking": "", "signature": ""})
                            pieces, delta = [block[1][i:i + 12] for i in range(0, len(block[1]), 12)], lambda p: {"type": "thinking_delta", "thinking": p}
                        else:
                            self.send("content_block_start", index=n, content_block={"type": "text", "text": ""})
                            pieces, delta = [block[1][i:i + 12] for i in range(0, len(block[1]), 12)], lambda p: {"type": "text_delta", "text": p}
                        for piece in pieces:
                            if stopped.is_set():
                                break
                            self.send("content_block_delta", index=n, delta=delta(piece))
                            if fake.pace:
                                time.sleep(fake.pace)
                        if block[0] == "think":
                            self.send("content_block_delta", index=n, delta={"type": "signature_delta", "signature": "c2ln"})
                        self.send("content_block_stop", index=n)
                        n += 1
                        if stopped.is_set():
                            break
                    self.send("message_delta", delta={"stop_reason": stop, "stop_sequence": None}, usage=dict(fake.usage, output_tokens=20))
                    self.send("message_stop")
                except OSError:
                    pass
        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def last(self, n=-1):
        """The newest message of a request, as text."""
        c = self.requests[n]["body"]["messages"][-1]["content"]
        return c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)


if __name__ == "__main__":  # inside a container: python fake_claude.py script.json seen.jsonl
    import sys
    fake = FakeClaude(9911)
    print("ready", flush=True)
    told = 0
    fake.script[:] = json.load(open(sys.argv[1]))
    while True:
        with fake.lock:
            for r in fake.requests[told:]:
                with open(sys.argv[2], "a") as f:
                    f.write(json.dumps(r) + "\n")
            told = len(fake.requests)
        time.sleep(0.1)
