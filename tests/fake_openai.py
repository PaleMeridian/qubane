"""A stand-in for OpenAI: its Responses API, its list of models and the sign-in with ChatGPT.

    ai = FakeOpenAI()           for tests: signing in goes back at once, as if you had agreed
    ai = FakeOpenAI(port=9001)  for a Qubane that runs: signing in shows a page. page=True or False chooses that as well

    ai.url + "/v1" with the key "key"                             the API. ai.good has the keys and tokens that are taken
    ChatGPT.issuer = ai.url, ChatGPT.resource = ai.url + "/v1"    the sign-in and the plan

Answers come from ai.script, a list of replies like fake_claude's. When it's empty, the messages themselves say what is answered
(tests/directions.py). In "!think" a | begins another part of the summary. The kind in "!error" can be one of Anthropic's names, which
becomes OpenAI's own, or any code of OpenAI's, such as "!error 429 subscription_sharing_usage_limit_exceeded Reached".

What can't be said in a chat is set here, or while it runs at ai.url/stand-in?life=60&plan=used-up (which also shows how it's set):

    life      seconds that access lasts after signing in or renewing it (3600)
    plan      covered, used-up, not-covered or unavailable
    revoked   1 ends the sign-in from ChatGPT's side: access and renewing are refused
    most      characters of a conversation that it takes in, before it says that the context is too long
    slow      seconds before it answers at all
    pace      seconds between the pieces of a reply
    trouble   down, busy or unpaid: every request to the API is refused with that

"!refuse" is a reply in which the model declines. "!refuse cyber", "!refuse bio" and "!refuse misalignment" are stopped by OpenAI, and "!refuse filter" by its
filter. "!redacted" is reasoning without a summary, as accounts get it that OpenAI hasn't verified. ai.switches has the troubles for a page with buttons.

Requests are checked as strictly as the real service does: with store and stream set, every call with its result, no field that it doesn't
know, and for a ChatGPT plan none of those it refuses. Where that was found: openai/openai-python (types/responses, _streaming.py), openai/codex
(codex-api/src/sse), the streams that vercel/ai recorded (packages/openai/src/responses/__fixtures__), OpenAI's pages on errors and
https://developers.openai.com/siwc/token-sharing-open-source with openclaw's extensions/openai/token-sharing-oauth.runtime.ts."""

import base64
import hashlib
import html
import itertools
import json
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tests import directions

REFUSED = ("background", "conversation", "max_output_tokens", "max_tool_calls", "metadata", "moderation", "multi_agent", "prompt", "prompt_cache_retention", "safety_identifier", "temperature", "top_logprobs", "top_p", "truncation", "user", "previous_response_id")
KNOWN = {*REFUSED, "model", "input", "instructions", "store", "stream", "stream_options", "tools", "tool_choice", "parallel_tool_calls", "reasoning", "include", "text", "service_tier", "prompt_cache_key", "prompt_cache_options", "context_management", "access_programs"}
PICTURES = "The image data you provided does not represent a valid image. Please check your input and try again with one of the following image formats: ['image/jpeg', 'image/png', 'image/gif', 'image/webp']."
NAME = "string does not match pattern. Expected a string that matches the pattern '^[a-zA-Z0-9_-]+$'."
PLAN = "chatgpt.tokens.use.direct"
PLANS = {"used-up": (429, "subscription_sharing_usage_limit_exceeded", "The usage limit for this app has been reached."),
         "not-covered": (403, "subscription_sharing_user_not_eligible", "ChatGPT plan usage is not available for this user."),
         "unavailable": (503, "subscription_sharing_usage_unavailable", "Usage availability could not be checked.")}
TROUBLE = {"down": (503, "service_unavailable_error", "The server is currently overloaded with other requests. Sorry about that! You can retry your request.", None, "server_is_overloaded"),
           "busy": (429, "tokens", "Rate limit reached for this model on tokens per min (TPM): Limit 30000, Used 29000, Requested 12528. Please try again in 23s.", None, "rate_limit_exceeded"),
           "unpaid": (429, "insufficient_quota", "You exceeded your current quota, please check your plan and billing details.", None, "insufficient_quota")}
POLICIES = {"cyber": ("cyber_policy", "This request was flagged for cyber policy."), "bio": ("bio_policy", "This request was flagged for biology policy."), "misalignment": ("misalignment_policy_violation", "This request violated the misalignment policy.")}
OWN = {"rate_limit_error": (429, "tokens", "rate_limit_exceeded"), "overloaded_error": (503, "service_unavailable_error", "server_is_overloaded"), "api_error": (500, "server_error", "server_error"),
       "authentication_error": (401, "invalid_request_error", "invalid_api_key"), "billing_error": (429, "insufficient_quota", "insufficient_quota"), "not_found_error": (404, "invalid_request_error", "model_not_found"),
       "invalid_request_error": (400, "invalid_request_error", None)}  # Anthropic's names: status, type and code


# ---------------------------------------------------------------- what all stand-ins of this kind have in common

def said_in(text):
    """What somebody wrote, without what Qubane puts in front of it in the same message."""
    while re.match(r"\s*[<\[]", text) and "\n\n" in text:
        text = text.split("\n\n", 1)[1]
    return text


def bridge(three, role, result):
    """Is the middle one of these only there because a service wants a reply between results and a message?"""
    return len(three) == 3 and [role(i) for i in three] == [result, "assistant", "user"] and '"Done."' in json.dumps(three[1])


def turns(items):
    """The input of the Responses API, as directions.reply wants it. What stands between two inputs is one turn of the assistant."""
    if isinstance(items, str):
        return [("user", items)]
    out = []
    for n, i in enumerate(items):
        if bridge(items[n - 1:n + 2], lambda i: i.get("role") or i["type"], "function_call_output"):
            continue
        if i["type"] == "function_call_output":
            out.append(("result", json.dumps(i["output"])))
        elif i["type"] == "message" and i["role"] != "assistant":
            out += [("user", said_in(i["content"]))] if isinstance(i["content"], str) else [("user", said_in(c["text"])) for c in i["content"] if c["type"] == "input_text"]
        elif not out or out[-1][0] != "assistant":
            out.append(("assistant", ""))
    return out


DECLINED = "I'm sorry, but I can't help with that."


def new_call():
    return "call_" + secrets.token_hex(12)


def pieces(text, size):
    return [text[i:i + size] for i in range(0, len(text), size)] if size else [text] if text else []


def counted(body):
    """Roughly the tokens of a request."""
    return len(re.sub(r'"data:[^"]*"', '"' + "-" * 4000 + '"', json.dumps([body.get("instructions"), body.get("tools"), body.get("input") or body.get("messages")]))) // 4


def length(blocks, *kinds):
    """Roughly the tokens of a reply."""
    return sum(len(json.dumps(b[2]) if b[0] == "tool" else b[1]) for b in blocks if b[0] in (kinds or ("think", "text", "tool"))) // 4 + 1


def used(body, blocks):
    """The usage that a Responses API tells. From the second request on, most of it comes from the cache."""
    n, m = counted(body), length(blocks)
    return {"input_tokens": n, "input_tokens_details": {"cached_tokens": n * 6 // 10 if len(turns(body["input"])) > 1 else 0}, "output_tokens": m, "output_tokens_details": {"reasoning_tokens": length(blocks, "think") - 1}, "total_tokens": n + m}


def events(blocks, body, usage, fail, seal=lambda text: "secret " + text, thoughts="summary", call=new_call, size=9, whole=False, limit="response.incomplete", phases=True, policies=None):
    """A reply as the events of the Responses API. What isn't an event, such as ("wait", 3), comes in between.
    fail(message, head, number): the events of an error in the middle. thoughts: summary, or text for services that show the reasoning itself.
    policies: what a service says when it stops the model. None: only the model itself declines, in its own words.
    seal: what stands in encrypted_content, or None. size: characters in a piece. whole: do calls come at once?"""
    count = itertools.count()
    head = dict({"id": "resp_" + secrets.token_hex(24), "object": "response", "created_at": int(time.time()), "status": "in_progress", "background": False, "error": None, "incomplete_details": None},
                **{k: body.get(k) for k in ("instructions", "model", "reasoning", "prompt_cache_key")}, tool_choice=body.get("tool_choice") or "auto", tools=body.get("tools") or [], store=False, output=[], parallel_tool_calls=True, usage=None, metadata={})
    e = lambda kind, **data: dict({"type": kind, "sequence_number": next(count)}, **data)
    yield e("response.created", response=head)
    yield e("response.in_progress", response=head)
    limited, out, why = any(b[0] in ("limit", "incomplete") for b in blocks), [], "max_output_tokens"
    for at, block in enumerate(blocks):
        kind, n = block[0], len(out)
        if kind in ("wait", "cut"):
            yield block
        elif kind in ("break", "error"):
            yield from fail(block[1] if kind == "break" else block[3], head, lambda: next(count))
            return
        elif kind == "failed":
            yield e("response.failed", response=dict(head, status="failed", error=block[1]))
            return
        elif kind in ("limit", "incomplete"):
            break
        elif kind == "refuse" and policies and block[1] in policies:
            yield from fail(policies[block[1]], head, lambda: next(count))
            return
        elif kind == "refuse" and policies is not None and (block[1] or not policies):
            limited, limit, why = True, "response.incomplete", "content_filter"
            break
        elif kind == "redacted":
            if thoughts == "summary" and seal and seal("x") != "x":  # the others hide nothing
                item = {"id": "rs_" + secrets.token_hex(24), "type": "reasoning", "summary": [], "encrypted_content": seal("hidden")}
                yield e("response.output_item.added", output_index=n, item=item)
                out.append(item)
                yield e("response.output_item.done", output_index=n, item=item)
        elif kind == "think":
            item, parts = {"id": "rs_" + secrets.token_hex(24), "type": "reasoning", "summary": []}, block[1].split("|") if thoughts == "summary" else [block[1]]
            where, (name, index) = {"item_id": item["id"], "output_index": n}, ("reasoning_summary_text", "summary_index") if thoughts == "summary" else ("reasoning_text", "content_index")
            yield e("response.output_item.added", output_index=n, item=dict(item, encrypted_content=seal("")) if seal else item)
            for i, text in enumerate(parts):
                if thoughts == "summary":
                    yield e("response.reasoning_summary_part.added", summary_index=i, part={"type": "summary_text", "text": ""}, **where)
                for piece in pieces(text, size):
                    yield e("response.%s.delta" % name, delta=piece, **where, **{index: i})
                yield e("response.%s.done" % name, text=text, **where, **{index: i})
                if thoughts == "summary":
                    yield e("response.reasoning_summary_part.done", summary_index=i, part={"type": "summary_text", "text": text}, **where)
            item = dict(item, summary=[{"type": "summary_text", "text": t} for t in parts]) if thoughts == "summary" else dict(item, content=[{"type": "reasoning_text", "text": block[1]}])
            out.append(dict(item, encrypted_content=seal(block[1])) if seal else item)
            yield e("response.output_item.done", output_index=n, item=out[-1])
        elif kind == "tool":
            item, raw = {"id": "fc_" + secrets.token_hex(24), "type": "function_call", "status": "in_progress", "arguments": "", "call_id": call(), "name": block[1]}, json.dumps(block[2])
            yield e("response.output_item.added", output_index=n, item=item)
            for piece in pieces(raw, 0 if whole else size):
                yield e("response.function_call_arguments.delta", item_id=item["id"], output_index=n, delta=piece)
            yield e("response.function_call_arguments.done", item_id=item["id"], output_index=n, arguments=raw)
            out.append(dict(item, status="completed", arguments=raw))
            yield e("response.output_item.done", output_index=n, item=out[-1])
        else:
            item = {"id": "msg_" + secrets.token_hex(24), "type": "message", "status": "in_progress", "content": [], "role": "assistant"}
            if phases:
                item["phase"] = "commentary" if phases != "final" and any(b[0] == "tool" for b in blocks[at:]) else "final_answer"
            where, part = {"item_id": item["id"], "output_index": n, "content_index": 0}, {"type": "output_text", "annotations": [], "logprobs": [], "text": ""}
            if kind == "refuse":  # in OpenAI's own form, or as any text
                block = ("text", DECLINED)
                if policies is not None:
                    part, full = {"type": "refusal", "refusal": ""}, {"type": "refusal", "refusal": DECLINED}
                    yield e("response.output_item.added", output_index=n, item=item)
                    yield e("response.content_part.added", part=part, **where)
                    for piece in pieces(DECLINED, size):
                        yield e("response.refusal.delta", delta=piece, **where)
                    yield e("response.refusal.done", refusal=DECLINED, **where)
                    yield e("response.content_part.done", part=full, **where)
                    out.append(dict(item, status="completed", content=[full]))
                    yield e("response.output_item.done", output_index=n, item=out[-1])
                    continue
            yield e("response.output_item.added", output_index=n, item=item)
            yield e("response.content_part.added", part=part, **where)
            for piece in pieces(block[1], size):
                yield e("response.output_text.delta", delta=piece, logprobs=[], **where)
            if len(block) > 2 and block[2] == "stay":
                yield ("wait", 20)
                yield ("cut",)
            yield e("response.output_text.done", text=block[1], logprobs=[], **where)
            yield e("response.content_part.done", part=dict(part, text=block[1]), **where)
            last = limited and blocks[at + 1][0] in ("limit", "incomplete")
            out.append(dict(item, status="incomplete" if last else "completed", content=[dict(part, text=block[1])]))
            yield e("response.output_item.done", output_index=n, item=out[-1])
    end = limit if limited else "response.completed"
    yield e(end, response=dict(head, status=end.split(".")[1], output=out, usage=usage, incomplete_details={"reason": why} if end == "response.incomplete" else None))


class Talk(BaseHTTPRequestHandler):
    """What the handlers have in common. fake: the stand-in that they belong to."""
    protocol_version, fake, chunked = "HTTP/1.1", None, False

    def log_message(self, *args):
        pass

    def raw(self, status, raw, kind="application/json", **headers):
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(raw)))
        self.send_header("x-request-id", "req_" + secrets.token_hex(16))
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), str(v))
        self.end_headers()
        self.wfile.write(raw)

    def json(self, status, data, **headers):
        self.raw(status, json.dumps(data).encode(), **headers)

    def page(self, title, body, status=200):
        self.raw(status, ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><title>%s</title><style>body{font:16px system-ui;max-width:26rem;margin:4rem auto;padding:0 1rem}"
                          "button,select,input{font:inherit;padding:.5rem .8rem;margin:.25rem 0;width:100%%;box-sizing:border-box}small{color:#666}</style><h1>%s</h1>%s<p><small>This is a stand-in for tests.</small>"
                          % (title, title, body)).encode(), "text/html; charset=utf-8")

    def who(self):
        return self.headers.get("authorization", "").removeprefix("Bearer ")

    def body(self):
        return self.rfile.read(int(self.headers.get("content-length") or 0))

    def asked(self):
        return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).items()}

    def tell(self, parts, chunked=True):
        """Send a stream: events of the Responses API, text as it is, or ("wait", seconds) and ("cut",). Real services send it in
        chunks, so that one which breaks off can be told from one that is over."""
        fake, self.close_connection = self.fake, True

        def put(raw):
            self.wfile.write(b"%x\r\n%s\r\n" % (len(raw), raw) if chunked else raw)
            self.wfile.flush()
        try:
            self.send_response(200)
            self.send_header("content-type", "text/event-stream; charset=utf-8")
            self.send_header("cache-control", "no-cache")
            self.send_header("connection", "close")
            if chunked:
                self.send_header("transfer-encoding", "chunked")
            self.end_headers()
            for p in parts:
                if isinstance(p, tuple):
                    if p[0] == "cut":
                        return self.connection.shutdown(socket.SHUT_RDWR)
                    fake.stop.wait(p[1])
                else:
                    put((p if isinstance(p, str) else "event: %s\ndata: %s\n\n" % (p["type"], json.dumps(p))).encode())
                    if fake.pace:
                        fake.stop.wait(fake.pace)
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
        except OSError:
            pass  # it was stopped

    def set(self):
        """The page on which a stand-in is changed while it runs."""
        for k, v in self.asked().items():
            if k in self.fake.knobs:
                setattr(self.fake, k, self.fake.knobs[k](v))
        self.json(200, {k: getattr(self.fake, k) for k in self.fake.knobs})

    def first(self, blocks):
        """What a reply begins with when that is an error: waits before it, then the error. Otherwise None, and nothing was waited for."""
        error = next((n for n, b in enumerate(blocks) if b[0] != "wait"), None)
        if error is None or blocks[error][0] != "error":
            return None
        for b in blocks[:error]:
            self.fake.stop.wait(b[1])
        return blocks[error]


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, address):
        if not isinstance(sys.exc_info()[1], OSError):  # somebody who hung up isn't worth a word
            super().handle_error(request, address)


class Stand:
    """A server that is a stand-in. port: 0 for any that is free."""
    knobs = {}

    def listen(self, port, handler):
        self.stop, self.lock, self.pace = threading.Event(), threading.RLock(), 0
        self.server = Server(("127.0.0.1", port), type("Handler", (handler,), {"fake": self}))
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def turn(self, **what):
        """For switches: what changes this, and what changes it back."""
        before = {k: getattr(self, k) for k in what}
        put = lambda values: [setattr(self, k, v) for k, v in values.items()]
        return lambda: put(what), lambda: put(before)

    def close(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()


def part(d):
    return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")


# ---------------------------------------------------------------- OpenAI

def without_items(rules, path=()):
    """Where a tool's rules have a list without saying of what. OpenAI refuses the whole request then."""
    if not isinstance(rules, dict):
        return None
    kinds = rules.get("type") if isinstance(rules.get("type"), list) else [rules.get("type")]
    if "array" in kinds and "items" not in rules:  # also with prefixItems
        return path
    inside = [(("properties", k), v) for k, v in (rules.get("properties") or {}).items()] + [((k, str(n)), v) for k in ("anyOf", "oneOf", "allOf") for n, v in enumerate(rules.get(k) or ())] + [((k,), rules.get(k)) for k in ("items", "additionalProperties")]
    return next((found for more, r in inside for found in [without_items(r, path + more)] if found is not None), None)


def wrong_with(body):
    """What OpenAI would refuse: (message, param, code). None when nothing is wrong."""
    if body.get("store") is not False or body.get("stream") is not True:
        return "store must be false and stream true", "store", None
    for name in body:
        if name in REFUSED:
            return "Unsupported parameter: " + name, name, "unsupported_parameter"
        if name not in KNOWN:
            return "Unknown parameter: '%s'." % name, name, "unknown_parameter"

    def long(name, text):
        if len(text) > 64:
            return "Invalid '%s': string too long. Expected a string with maximum length 64, but got a string with length %d instead." % (name, len(text)), name, "string_above_max_length"
    if long("prompt_cache_key", body.get("prompt_cache_key") or ""):
        return long("prompt_cache_key", body["prompt_cache_key"])
    ttl = (body.get("prompt_cache_options") or {}).get("ttl", "30m")
    if ttl not in ("30m", "12h"):
        return "Invalid value: '%s'. Supported values are: '30m' and '12h'." % ttl, "prompt_cache_options.ttl", "invalid_value"
    calls, done, items = [], set(), body["input"]
    for n, i in enumerate(items):
        if i["type"] in ("function_call", "function_call_output") and long("input[%d].call_id" % n, i["call_id"]):
            return long("input[%d].call_id" % n, i["call_id"])
        if i["type"] == "function_call":
            json.loads(i["arguments"])
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", i["name"]):
                return "Invalid 'input[%d].name': %s" % (n, NAME), "input[%d].name" % n, "invalid_value"
            if i["call_id"] in calls:
                return "Duplicate function call with call_id %s." % i["call_id"], "input", None
            calls.append(i["call_id"])
        elif i["type"] == "function_call_output":
            if i["call_id"] not in calls or i["call_id"] in done:
                return "No tool call found for function call output with call_id %s." % i["call_id"], "input", None
            if not isinstance(i["output"], str) and not all(c["type"] in ("input_text", "input_image") for c in i["output"]):
                return "wrong output", "input[%d].output" % n, "invalid_value"
            done.add(i["call_id"])
        elif i["type"] == "message":
            if i["role"] not in ("user", "assistant", "developer") or not i["content"]:
                return "wrong message", "input[%d]" % n, "invalid_value"
            for c in i["content"]:
                if c["type"] not in (("output_text",) if i["role"] == "assistant" else ("input_text", "input_image")) or "text" in c and not c["text"]:
                    return "Invalid value: '%s'." % c["type"], "input[%d].content[0]" % n, "invalid_value"
        elif i["type"] == "reasoning":
            if not i.get("encrypted_content") or "summary" not in i:
                return "reasoning without its content", "input[%d]" % n, None
            if not i["encrypted_content"].startswith("secret "):
                return "The encrypted content %s... could not be verified. Reason: Encrypted content could not be decrypted or parsed." % i["encrypted_content"][:4], "input[%d].encrypted_content" % n, "invalid_encrypted_content"
            if n + 1 == len(items) or items[n + 1]["type"] == "message" and items[n + 1]["role"] != "assistant":
                return "Item %d of type 'reasoning' was provided without its required following item." % n, "input", None
        else:
            return "Invalid value: '%s'." % i["type"], "input[%d].type" % n, "invalid_value"
        for c in i.get("content") or i.get("output") or ():
            if isinstance(c, dict) and c["type"] == "input_image" and not re.match(r"data:image/(jpeg|png|gif|webp);base64,[A-Za-z0-9+/]", c["image_url"]):
                return PICTURES, "input", "invalid_image_format"
    if set(calls) - done:
        return "No tool output found for function call %s." % next(c for c in calls if c not in done), "input", None
    for n, t in enumerate(body.get("tools", [])):
        if t["type"] != "function" or t["strict"] is not False or not t["parameters"]:
            return "wrong tool", "tools[%d]" % n, "invalid_value"
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", t["name"]):
            return "Invalid 'tools[%d].name': %s" % (n, NAME), "tools[%d].name" % n, "invalid_value"
        where = without_items(t["parameters"])
        if t["parameters"].get("type") != "object" or where is not None:
            why = "schema must be a JSON Schema of 'type: \"object\"', got 'type: \"%s\"'." % t["parameters"].get("type") if where is None else "In context=%r, array schema missing items." % (where,)
            return "Invalid schema for function '%s': %s" % (t["name"], why), "tools[%d].parameters" % n, "invalid_function_parameters"


class OpenAIHandler(Talk):
    def no(self, status, kind, said, param=None, code=None, **headers):
        self.json(status, {"error": {"message": said, "type": kind, "param": param, "code": code}}, **headers)

    def allowed(self):
        """Is the key or the access good? Otherwise it's refused here."""
        fake, who = self.fake, self.who()
        if who in fake.good and time.time() < fake.until.get(who, 1e12):
            return True
        if who.startswith("access"):  # OpenAI's page on errors has {"detail"} for what is refused before it gets to Responses
            self.json(401, {"detail": "The access token is expired or was revoked."})
        else:
            self.no(401, "invalid_request_error", "Incorrect API key provided: %s***. You can find your API key at https://platform.openai.com/account/api-keys." % who[:3], code="invalid_api_key")

    def do_GET(self):
        fake, path = self.fake, urllib.parse.urlsplit(self.path).path
        if path == "/stand-in":
            return self.set()
        if path == "/.well-known/openid-configuration":
            return self.json(200, {"issuer": fake.url, "authorization_endpoint": fake.url + "/api/accounts/authorize", "token_endpoint": fake.url + "/api/accounts/oauth/token", "revocation_endpoint": fake.url + "/revoke"})
        if path in ("/api/accounts/authorize", "/api/accounts/authorize/decide"):
            return self.authorize(self.asked(), path.endswith("decide"))
        if path != "/v1/models":
            return self.no(404, "invalid_request_error", "Invalid URL (GET %s)" % path)
        if not self.allowed():
            return
        if fake.trouble == "down":
            return self.no(*TROUBLE["down"])
        self.json(200, {"models": fake.plan_models} if self.who().startswith("access") else {"object": "list", "data": [{"id": m, "object": "model", "created": 1780000000, "owned_by": "system"} for m in fake.models]})

    def do_POST(self):
        fake, raw = self.fake, self.body()
        if self.path in ("/api/accounts/oauth/token", "/revoke"):
            with fake.lock:
                return self.sign_in({k: v[0] for k, v in urllib.parse.parse_qs(raw.decode()).items()})
        if not self.path.endswith("/v1/responses"):
            return self.no(404, "invalid_request_error", "Invalid URL (POST %s)" % self.path)
        if not self.allowed():
            return
        if fake.trouble in TROUBLE:
            return self.no(*TROUBLE[fake.trouble])
        body = json.loads(raw)
        if not body:
            return self.no(400, "invalid_request_error", "Missing required parameter: 'model'.", "model", "missing_required_parameter")
        if fake.slow:
            fake.requests.append({"body": body, "who": self.who()})
            fake.stop.wait(fake.slow)
        bad = wrong_with(body)
        if bad:
            fake.refuse.append(bad[0])
            return self.no(400, "invalid_request_error", *bad)
        if self.who().startswith("access") and fake.plan in PLANS:
            status, code, said = PLANS[fake.plan]
            return self.no(status, "invalid_request_error", said, code=code)
        effort, have = body.get("reasoning", {}).get("effort"), fake.efforts.get(body["model"], ("low", "medium", "high", "xhigh", "max"))
        if effort and effort not in have:
            return self.no(400, "invalid_request_error", "Unsupported value: '%s' is not supported with the '%s' model. Supported values are: %s." % (effort, body["model"], ", ".join("'%s'" % h for h in have)), "reasoning.effort", "unsupported_value")
        if fake.most and len(json.dumps(body["input"])) > fake.most:
            return self.no(400, "invalid_request_error", "Your input exceeds the context window of this model. Please adjust your input and try again.", "input", "context_length_exceeded")
        if not body.get("tools"):
            fake.asked.append(body)
            return self.tell(events([("text", "A fitting title" if "title" in body["instructions"] else "It costs 42 euros.")], body, fake.usage, self.broken))
        with fake.lock:
            fake.requests.append({"body": body, "who": self.who()})
            blocks = fake.script.pop(0) if fake.script else None
        if blocks is not None:
            if blocks[0][0] == "error":
                return self.json(blocks[0][1], blocks[0][2], **(blocks[0][3] if len(blocks[0]) > 3 else {}))
            return self.tell(events(blocks, body, fake.usage, self.broken, phases="final"), chunked=False)
        blocks = directions.reply(turns(body["input"]))
        error = self.first(blocks)
        if error:
            _, status, kind, said, options = error
            own, sort, code = OWN.get(kind, (status, "invalid_request_error", kind))
            return self.no(own if status == 529 else status, sort, said, code=code, **({"retry_after": options["after"]} if "after" in options else {}))
        self.tell(events(blocks, body, used(body, blocks), self.broken, policies=POLICIES))

    def broken(self, said, head, number):
        """An error in the middle: first on its own, then with the reply that failed, as in vercel/ai's openai-error.1.chunks.txt. For what a policy
        stops there is only the second, as in codex (codex-api/src/sse/responses.rs)."""
        if isinstance(said, tuple):
            yield {"type": "response.failed", "sequence_number": number(), "response": dict(head, status="failed", error={"code": said[0], "message": said[1]})}
            return
        code = "server_is_overloaded" if re.search("overload", said, re.I) else "rate_limit_exceeded" if re.search("rate limit", said, re.I) else said if re.fullmatch(r"[a-z]+(_[a-z]+)+", said) else "server_error"
        yield {"type": "error", "sequence_number": number(), "error": {"type": code, "code": code, "message": said, "param": None}}
        yield {"type": "response.failed", "sequence_number": number(), "response": dict(head, status="failed", error={"code": code, "message": said})}

    # -- ChatGPT's sign-in

    def authorize(self, asked, decided):
        fake = self.fake
        back, returning = urllib.parse.urlsplit(asked.get("redirect_uri", "")), asked.get("client_id") in fake.clients
        for wrong, what in ((not returning and asked.get("client_id") != "dynamic_agent_client", "client_id"), (back.scheme != "http" or back.hostname != "127.0.0.1" or not back.port or not back.path.strip("/"), "redirect_uri"),
                            (asked.get("response_type") != "code", "response_type"), (asked.get("resource") != fake.url + "/v1", "resource"), (asked.get("code_challenge_method") != "S256" or len(asked.get("code_challenge", "")) != 43, "code_challenge"),
                            (not asked.get("state") or not asked.get("nonce"), "state"), (not asked.get("ext_agent_host_id", "").startswith("urn:uuid:"), "ext_agent_host_id"), (returning and "agent_name_hint" in asked, "agent_name_hint")):
            if wrong:
                return self.page("Something went wrong", "<p>The request has a wrong <code>%s</code>." % what, 400)
        fake.nonce, choice = asked["nonce"], asked.get("choice", "") if decided else "" if fake.page else "allow"
        if not choice:
            fields = "".join("<input type=hidden name='%s' value='%s'>" % (html.escape(k, True), html.escape(v, True)) for k, v in asked.items() if k not in ("choice", "account"))
            people = "".join("<option%s>%s</option>" % (" selected" if p == asked.get("login_hint") else "", p) for p in fake.people)
            return self.page("Sign in with ChatGPT", "<form action='/api/accounts/authorize/decide'>%s<p><label>Account <select name=account>%s</select></label><p><b>%s</b> would like to know who you are, and to use your ChatGPT plan."
                             "<p><button name=choice value=allow>Allow</button><button name=choice value=without>Allow, but without the plan</button><button name=choice value=deny>Don't allow</button></form>" % (fields, people, html.escape(asked.get("agent_name_hint") or "This app")))
        send = lambda **answer: self.raw(302, b"", Location=asked["redirect_uri"] + "?" + urllib.parse.urlencode(dict(answer, state=asked["state"])))
        if choice == "deny":
            return send(error="access_denied", error_description="The user denied the request.")
        who = next((asked[k] for k in ("account", "login_hint") if asked.get(k) in fake.people), next(iter(fake.people)))
        with fake.lock:
            client = asked["client_id"] if returning else "oaiapp_%d" % (len(fake.clients) + 1)
            fake.clients.add(client)
            scope, code = " ".join(s for s in fake.scope.split() if s != PLAN or choice == "allow"), "ac_" + secrets.token_urlsafe(24)
            fake.codes[code] = {"client": client, "scope": scope, "who": who, "challenge": asked["code_challenge"], "back": asked["redirect_uri"], "nonce": asked["nonce"]}
        send(code=code, scope=scope, **({} if returning else {"client_id": client}))

    def sign_in(self, form):
        fake = self.fake
        fake.forms.append(form)
        ended = lambda said: self.json(400, {"error": "invalid_grant", "error_description": said})
        over = lambda code, said: self.no(400, "invalid_request_error", said, code=code)
        if self.path == "/revoke":
            if form.get("token") == "refresh%d" % fake.count:
                fake.good, fake.count = {g for g in fake.good if not g.startswith("access")}, fake.count + 1  # so that no token fits any more
            return self.raw(200, b"")
        if form.get("resource") != fake.url + "/v1":
            return self.json(400, {"error": "invalid_target", "error_description": "The resource is missing."})
        if form["grant_type"] == "refresh_token":
            if fake.revoked:
                return over("refresh_token_invalidated", "Your session has ended. Please log in again.")
            if form["refresh_token"] != "refresh%d" % fake.count:
                return over("refresh_token_reused", "Your refresh token has already been used to generate a new access token. Please try signing in again.")
            grant = dict(fake.grant, nonce=None)
        elif form["code"] == "c":  # tests that don't go by the page
            grant = {"scope": fake.scope, "who": next(iter(fake.people)), "nonce": fake.nonce}
        else:
            grant = fake.codes.pop(form["code"], None)  # each works once
            if not grant or grant["client"] != form["client_id"] or grant["back"] != form["redirect_uri"]:
                return ended("The authorization code is invalid or was used.")
            if base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).decode().rstrip("=") != grant["challenge"]:
                return ended("The code verifier is wrong.")
        fake.count, fake.grant, fake.revoked, now = fake.count + 1, grant, 0, time.time()
        access = "access%d" % fake.count
        fake.good.add(access)
        fake.until[access] = now + fake.life
        who = part({"iss": fake.url, "aud": form["client_id"], "iat": now, "exp": now + 3600, "nonce": grant["nonce"], "sub": fake.people[grant["who"]], "email": grant["who"]})
        self.json(200, {"access_token": access, "refresh_token": "refresh%d" % fake.count, "id_token": part({}) + "." + who + ".x", "expires_in": fake.life, "scope": grant["scope"], "token_type": "Bearer"})


class FakeOpenAI(Stand):
    knobs = {"life": int, "plan": str, "revoked": int, "most": int, "slow": float, "pace": float, "trouble": str}

    def __init__(self, port=0, page=None):
        self.page = bool(port) if page is None else page  # does signing in show a page?
        self.script, self.requests, self.asked, self.forms, self.refuse = [], [], [], [], []
        self.models = ["gpt-6.2-sol", "gpt-6-luna", "gpt-6.3-astra", "gpt-6.2-sol-2026-06-01", "gpt-image-2.6-flare", "gpt-realtime-2.1", "text-embedding-3", "gpt-5.5", "o4-mini"]
        self.plan_models = [{"slug": "gpt-6.2-sol", "display_name": "GPT-6.2 Sol", "visibility": "list"}, {"slug": "gpt-6-luna", "display_name": "GPT-6 Luna", "visibility": "list", "context_window": 100000, "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}]},
                            {"slug": "hidden", "display_name": "x", "visibility": "hide"}]
        self.efforts = {"gpt-5.5": ("none", "low", "medium", "high", "xhigh")}
        self.good, self.until, self.count, self.nonce, self.scope = {"key"}, {}, 0, "", "openid profile email offline_access resource.invoke " + PLAN
        self.people, self.clients, self.codes, self.grant = {"me@example.com": "user-1", "other@example.com": "user-2"}, {"oaiapp_1"}, {}, {}
        self.usage = {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 600, "cache_write_tokens": 100}, "output_tokens": 50}  # of the replies in script
        self.life, self.plan, self.revoked, self.most, self.slow, self.trouble = 3600, "covered", 0, 0, 0, ""
        self.listen(port, OpenAIHandler)
        self.switches = {"service down": self.turn(trouble="down"), "slow": self.turn(pace=0.3), "too many requests": self.turn(trouble="busy"), "no credit": self.turn(trouble="unpaid"),
                         "sign-in expired": self.turn(revoked=1), "plan used up": self.turn(plan="used-up"), "plan not covered": self.turn(plan="not-covered"), "chats are too long": self.turn(most=30000)}

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        if name == "revoked" and value:
            self.good = {g for g in self.good if not g.startswith("access")}
