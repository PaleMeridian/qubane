"""A stand-in for OpenAI, for tests: its Responses API, its list of models and the sign-in with ChatGPT.

A script is a list of replies, like fake_claude's. Requests are checked as strictly as the real service does: with store and
stream set, every call with its result, and for a ChatGPT plan none of the fields it refuses."""

import base64
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REFUSED = ("background", "conversation", "max_output_tokens", "max_tool_calls", "metadata", "moderation", "multi_agent", "prompt", "prompt_cache_retention", "safety_identifier", "temperature", "top_logprobs", "top_p", "truncation", "user", "previous_response_id")


def wrong_with(body):
    if body.get("store") is not False or body.get("stream") is not True:
        return "store must be false and stream true"
    for name in REFUSED:
        if name in body:
            return "Unsupported parameter: " + name
    calls, done = [], set()
    for i in body["input"]:
        if i["type"] == "function_call":
            json.loads(i["arguments"])
            calls.append(i["call_id"])
        elif i["type"] == "function_call_output":
            if i["call_id"] not in calls or i["call_id"] in done:
                return "No tool call found for function call output with call_id " + i["call_id"]
            done.add(i["call_id"])
        elif i["type"] == "message":
            if i["role"] not in ("user", "assistant", "developer") or not i["content"]:
                return "wrong message"
            for c in i["content"]:
                if c["type"] not in (("output_text",) if i["role"] == "assistant" else ("input_text", "input_image")) or "text" in c and not c["text"]:
                    return "wrong content " + c["type"]
        elif i["type"] == "reasoning":
            if not i.get("encrypted_content") or "summary" not in i:
                return "reasoning without its content"
        else:
            return "wrong item " + i["type"]
    if set(calls) - done:
        return "No tool output found for function call " + calls[-1]
    for t in body.get("tools", []):
        if t["type"] != "function" or t["strict"] is not False or not t["parameters"]:
            return "wrong tool"


class FakeOpenAI:
    def __init__(self):
        self.script, self.requests, self.asked, self.forms, self.refuse = [], [], [], [], []
        self.models = ["gpt-6.2-sol", "gpt-6-luna", "gpt-6.3-astra", "gpt-6.2-sol-2026-06-01", "gpt-image-2.6-flare", "gpt-realtime-2.1", "text-embedding-3", "gpt-5.5", "o4-mini"]
        self.efforts = {"gpt-5.5": ("none", "low", "medium", "high", "xhigh")}
        self.good, self.count, self.nonce, self.scope = {"key"}, 0, "", "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
        self.usage = {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 600, "cache_write_tokens": 100}, "output_tokens": 50}
        self.stop, self.most, self.slow, fake = threading.Event(), None, 0, self  # most: characters it takes in. slow: seconds before it answers at all

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def json(self, status, data, **headers):
                raw = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                for k, v in headers.items():
                    self.send_header(k.replace("_", "-"), v)
                self.end_headers()
                self.wfile.write(raw)

            def who(self):
                return self.headers.get("authorization", "").removeprefix("Bearer ")

            def do_GET(self):
                if self.path == "/.well-known/openid-configuration":
                    return self.json(200, {"revocation_endpoint": fake.url + "/revoke"})
                if self.path.startswith("/api/accounts/authorize?"):  # as if you had signed in and agreed
                    asked = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).items()}
                    fake.nonce = asked["nonce"]
                    return self.json(302, {}, Location=asked["redirect_uri"] + "?" + urllib.parse.urlencode({"code": "c", "state": asked["state"], "client_id": "oaiapp_1", "scope": fake.scope}))
                if self.who() not in fake.good:
                    return self.json(401, {"error": {"code": "invalid_api_key", "message": "Incorrect API key provided"}})
                if self.who().startswith("access"):
                    return self.json(200, {"models": [{"slug": "gpt-6.2-sol", "display_name": "GPT-6.2 Sol", "visibility": "list"}, {"slug": "gpt-6-luna", "display_name": "GPT-6 Luna", "visibility": "list", "context_window": 100000, "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}]}, {"slug": "hidden", "display_name": "x", "visibility": "hide"}]})
                self.json(200, {"data": [{"id": m} for m in fake.models]})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["content-length"]))
                if self.path in ("/api/accounts/oauth/token", "/revoke"):
                    return self.sign_in({k: v[0] for k, v in urllib.parse.parse_qs(raw.decode()).items()})
                body = json.loads(raw)
                if not self.path.endswith("/v1/responses"):
                    return self.json(404, {"error": {"message": "Not found"}})
                if not body:
                    return self.json(400, {"error": {"message": "Missing required parameter: model"}})
                if self.who() not in fake.good:
                    return self.json(401, {"error": {"code": "invalid_api_key", "message": "Incorrect API key provided"}})
                if fake.slow:
                    fake.requests.append({"body": body, "who": self.who()})
                    fake.stop.wait(fake.slow)
                bad = wrong_with(body)
                if bad:
                    fake.refuse.append(bad)
                    return self.json(400, {"error": {"type": "invalid_request_error", "message": bad}})
                effort = body.get("reasoning", {}).get("effort")
                if effort and effort not in fake.efforts.get(body["model"], ("low", "medium", "high", "xhigh", "max")):
                    return self.json(400, {"error": {"type": "invalid_request_error", "param": "reasoning.effort", "code": "unsupported_value", "message": "Unsupported value: '%s' is not supported with this model." % effort}})
                if fake.most and len(json.dumps(body["input"])) > fake.most:
                    return self.json(400, {"error": {"code": "context_length_exceeded", "message": "Your input exceeds the context window of this model."}})
                if not body.get("tools"):
                    fake.asked.append(body)
                    return self.stream([("text", "A fitting title" if "title" in body["instructions"] else "It costs 42 euros.")])
                fake.requests.append({"body": body, "who": self.who()})
                reply = fake.script.pop(0) if fake.script else [("text", "Done.")]
                if reply[0][0] == "error":
                    return self.json(reply[0][1], reply[0][2], **(reply[0][3] if len(reply[0]) > 3 else {}))
                self.stream(reply)

            def sign_in(self, form):
                fake.forms.append(form)
                if self.path == "/revoke":
                    return self.json(200, {})
                if form["grant_type"] == "refresh_token" and form["refresh_token"] != "refresh%d" % fake.count:
                    return self.json(400, {"error": {"code": "refresh_token_reused", "message": "used"}})
                fake.count += 1
                fake.good = {"key", "access%d" % fake.count}
                part = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
                who = part({"iss": fake.url, "aud": form["client_id"], "exp": 4e9, "nonce": fake.nonce, "sub": "user-1", "email": "me@example.com"})
                self.json(200, {"access_token": "access%d" % fake.count, "refresh_token": "refresh%d" % fake.count, "id_token": part({}) + "." + who + ".x", "expires_in": 3600, "scope": fake.scope, "token_type": "Bearer"})

            def send(self, kind, **data):
                self.wfile.write(("event: %s\ndata: %s\n\n" % (kind, json.dumps(dict(data, type=kind)))).encode())
                self.wfile.flush()

            def stream(self, reply):
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("connection", "close")
                self.end_headers()
                self.close_connection = True
                end = "completed"
                try:
                    self.send("response.created", response={"id": "r"})
                    for n, block in enumerate(reply):
                        if block[0] == "wait":
                            fake.stop.wait(block[1])
                        elif block[0] == "cut":
                            return
                        elif block[0] == "failed":
                            return self.send("response.failed", response={"error": block[1]})
                        elif block[0] == "incomplete":
                            end = "incomplete"
                        elif block[0] == "think":
                            self.send("response.output_item.added", output_index=n, item={"type": "reasoning", "summary": []})
                            for i, text in enumerate(block[1].split("|")):
                                self.send("response.reasoning_summary_part.added", output_index=n, summary_index=i)
                                self.send("response.reasoning_summary_text.delta", output_index=n, delta=text)
                            self.send("response.output_item.done", output_index=n, item={"id": "rs_1", "type": "reasoning", "summary": [{"type": "summary_text", "text": t} for t in block[1].split("|")], "encrypted_content": "secret " + block[1]})
                        elif block[0] == "tool":
                            item = {"type": "function_call", "id": "fc", "call_id": "call_%d_%d" % (len(fake.requests), n), "name": block[1], "arguments": ""}
                            self.send("response.output_item.added", output_index=n, item=item)
                            raw = json.dumps(block[2])
                            for i in range(0, len(raw), 9):
                                self.send("response.function_call_arguments.delta", output_index=n, delta=raw[i:i + 9])
                            self.send("response.output_item.done", output_index=n, item=dict(item, arguments=raw))
                        else:
                            self.send("response.output_item.added", output_index=n, item={"type": "message", "role": "assistant", "content": []})
                            for i in range(0, len(block[1]), 9):
                                self.send("response.output_text.delta", output_index=n, delta=block[1][i:i + 9])
                            if len(block) > 2 and block[2] == "stay":
                                fake.stop.wait(20)
                                return
                            self.send("response.output_item.done", output_index=n, item={"type": "message", "phase": "final_answer", "content": [{"type": "output_text", "text": block[1]}]})
                    self.send("response." + end, response=dict({"usage": fake.usage}, **({"incomplete_details": {"reason": "max_output_tokens"}} if end == "incomplete" else {})))
                except OSError:
                    pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()
