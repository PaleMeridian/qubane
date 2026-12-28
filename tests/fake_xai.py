"""A stand-in for xAI, for tests: its sign-in with a code, its lists of models and its Responses API. It's as strict as the real
one: a refresh token works once, a token that has ended is a 403, and results of tools are only text."""

import base64
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ENDED = {"code": "unauthenticated", "error": "The OAuth2 access token could not be validated. [WKE=unauthenticated:bad-credentials]"}
NOT_COVERED = {"code": "permission_denied", "error": "The caller does not have permission to execute the specified operation"}
USED_UP = {"code": "permission_denied", "error": "You have either run out of available resources or do not have an active Grok subscription. Manage subscriptions at https://grok.com"}


def part(d):
    return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")


class FakeXai:
    def __init__(self):
        self.script, self.requests, self.asked, self.forms, self.agents = [], [], [], [], set()
        self.answers = []      # what the sign-in says before it works, such as "authorization_pending"
        self.refuse = None     # the answer to every request: (status, body)
        self.count, self.good, self.life = 0, set(), 3600
        self.models = [
            {"id": "grok-4.3", "input_modalities": ["text", "image"], "reasoning_efforts": ["none", "low", "high"]}, {"id": "grok-4.20-0309-reasoning", "input_modalities": ["text"]},
            {"id": "grok-4.7", "input_modalities": ["text", "image"], "api_backend": "responses", "reasoning_efforts": [{"value": "low"}, {"value": "medium"}, {"value": "high"}]}, {"id": "grok-4.20-multi-agent"}, {"id": "grok-build-0.1", "input_modalities": ["text", "image"]}]
        self.billing = {"creditUsagePercent": 12.5, "currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY", "end": "2027-01-03T10:00:00Z"}}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def json(self, status, data):
                raw = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def refused(self):
                fake.agents.add(self.headers.get("user-agent"))
                if not self.headers.get("x-grok-client-version") or self.headers.get("x-xai-token-auth") != "xai-grok-cli":
                    self.json(426, {"code": "x", "error": "Upgrade required"})
                elif self.headers.get("authorization", "").removeprefix("Bearer ") not in fake.good:
                    self.json(403, ENDED)
                elif fake.refuse:
                    self.json(*fake.refuse)
                else:
                    return False
                return True

            def do_GET(self):
                if self.path == "/.well-known/openid-configuration":
                    return self.json(200, {"revocation_endpoint": fake.url + "/oauth2/revoke"})
                if self.refused():
                    return
                if self.path == "/v1/billing?format=credits":
                    return self.json(200, {"config": fake.billing, "subscription_tier": "X Premium"})
                self.json(200, {"data": [dict(m, context_window=256000) for m in fake.models] + [{"id": "grok-imagine"}] if fake.models else []})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["content-length"])).decode()
                if self.path.startswith("/oauth2/"):
                    return self.sign_in({k: v[0] for k, v in urllib.parse.parse_qs(raw).items()})
                body = json.loads(raw)
                assert self.headers["x-grok-model-override"] == body["model"]
                if self.refused():
                    return
                for i in body["input"]:
                    if i["type"] == "function_call_output" and not isinstance(i["output"], str):
                        return self.json(400, {"code": "invalid-argument", "error": "output must be a string"})
                if '"pattern"' in json.dumps(body.get("tools", [])) or '"format"' in json.dumps(body.get("tools", [])):
                    return self.json(400, {"code": "invalid-argument", "error": "[invalid_client_tool_schema] unsupported regex pattern"})
                (fake.requests if body.get("tools") else fake.asked).append(body)
                self.stream((fake.script.pop(0) if fake.script else [("text", "Done.")]) if body.get("tools") else [("text", "ok")])

            def sign_in(self, form):
                fake.forms.append((self.path, form))
                if self.path == "/oauth2/revoke":
                    return self.json(200, {})
                if self.path == "/oauth2/device/code":
                    return self.json(200, {"device_code": "device", "user_code": "ABCD-1234", "verification_uri": fake.url + "/device", "verification_uri_complete": fake.url + "/device?user_code=ABCD-1234", "expires_in": 1800, "interval": 0.05})
                if form["grant_type"] == "refresh_token":
                    if form["refresh_token"] != "refresh%d" % fake.count:
                        return self.json(400, {"error": "invalid_grant", "error_description": "used"})
                elif fake.answers:
                    answer = fake.answers.pop(0)
                    return self.json(403 if answer == "permission_denied" else 400, {"error": answer})
                fake.count += 1
                access = "h." + part({"exp": time.time() + fake.life, "n": fake.count}) + ".x"
                fake.good = {access}
                self.json(200, {"access_token": access, "refresh_token": "refresh%d" % fake.count, "id_token": "h." + part({"sub": "u1", "email": "me@example.com"}) + ".x", "expires_in": 21600})

            def send(self, kind, **data):
                self.wfile.write(("event: %s\ndata: %s\n\n" % (kind, json.dumps(dict(data, type=kind)))).encode())
                self.wfile.flush()

            def stream(self, reply):
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                for n, block in enumerate(reply):
                    if block[0] == "failed":
                        return self.send("error", **block[1])
                    if block[0] == "think":
                        item = {"type": "reasoning", "summary": [{"type": "summary_text", "text": block[1]}], "encrypted_content": "secret " + block[1]}
                        self.send("response.output_item.added", output_index=n, item={"type": "reasoning", "summary": []})
                        self.send("response.reasoning_summary_text.delta", output_index=n, delta=block[1])
                    elif block[0] == "tool":
                        item = {"type": "function_call", "call_id": "call_%d_%d" % (len(fake.requests), n), "name": block[1], "arguments": json.dumps(block[2])}
                    else:
                        item = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": block[1]}]}
                        self.send("response.output_item.added", output_index=n, item=dict(item, content=[]))
                        self.send("response.output_text.delta", output_index=n, delta=block[1])
                    self.send("response.output_item.done", output_index=n, item=item)
                self.send("response.completed", response={"usage": {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 600}, "output_tokens": 50}})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
