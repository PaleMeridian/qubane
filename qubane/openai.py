"""OpenAI's models, through its Responses API: with a key, or with your ChatGPT plan after signing in. Other services that work
like it are asked in the same way, or through the older Chat Completions when they only have that.

https://developers.openai.com/api/docs/guides/reasoning and https://developers.openai.com/siwc/token-sharing-open-source"""

import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
import uuid

from . import completions
from .llm import EFFORTS, Keyed, ModelError, ask, events, leveled, raw, read, seconds, version, whole, window

VERSIONED = re.compile(r"/v\d+\w*(/|$)")  # an address that says itself which version it is, such as https://host/v1beta/openai
TOO_LONG = re.compile(r"context.{0,3}(length|window)|maximum context|too many tokens|input is too long", re.I)


MISSING = (404, 405, 501)  # what a service answers when it doesn't have something
CLEAR = (400, 401, 402, 413, 422, 429, 502, 503, 504)  # and what isn't about that. The rest can be: many answer 403 or 500 for what they don't have, or send a web page


class OpenAI(Keyed):
    id = kind = "openai"
    name, home = "OpenAI API", "https://api.openai.com/v1"
    apart = False  # can results of tools only be text?
    old = None     # does it only have Chat Completions? None as long as that isn't known
    sure = False   # did a reply come in that way?
    first = None   # the error of Responses, after which it's asked through Chat Completions as well

    def official(self):
        return self.url.rstrip("/") == self.home

    def _open(self, method, path, body=None, timeout=600, hold=None):
        key = self.key
        url = self.url.rstrip("/")
        return ask(url + ("" if VERSIONED.search(urllib.parse.urlsplit(url).path) else "/v1") + path, method, {"authorization": "Bearer " + key} if key else {}, body, timeout, hold=hold)

    def _has(self, path):
        """Does the service have this? A request without anything in it costs nothing."""
        conn, response = self._open("POST", path, {}, timeout=30)
        with contextlib.closing(conn):
            return None if response.status >= 500 and response.status not in MISSING or response.status in (401, 403, 429) else response.status not in MISSING  # None: it can't tell now, such as while it starts

    # ---------------------------------------------------------------- errors

    def _error(self, response):
        text = raw(response).decode(errors="replace")
        try:
            found = json.loads(text)
            error = found.get("error") if isinstance(found.get("error"), dict) else {"message": found.get("error") or found.get("detail") or found.get("message") or text[:300]}
        except (ValueError, AttributeError):
            error = {"message": "%s answered with status %d%s" % (self.name, response.status, ": " + text[:300] if text.strip() and "<" not in text else ".")}
        e = self.wrong(error, response.status, seconds(response.headers))
        e.status = response.status
        return e

    def wrong(self, error, status=0, after=None):
        """OpenAI's errors, with the names that Anthropic's have."""
        code, text = str(error.get("code") or error.get("type") or ""), str(error.get("message") or error.get("code") or "unknown error")
        if not status and code.isdigit():  # in the middle of a stream
            status = int(code)
        if code == "context_length_exceeded" or status in (0, 400, 413) and TOO_LONG.search(text):
            return ModelError("invalid_request_error", "prompt is too long: " + text)
        if code == "subscription_sharing_usage_limit_exceeded":
            return ModelError("rate_limit_error", "The limit of your ChatGPT plan for Qubane is reached. ChatGPT's settings show it under Usage.", after=after, final=True)
        if code == "subscription_sharing_user_not_eligible":
            return ModelError("permission_error", "ChatGPT says that this account or workspace can't use its plan in other apps.")
        if code in ("insufficient_quota", "billing_hard_limit_reached"):
            return ModelError("billing_error", "Your OpenAI account has no credit left, or reached its spending limit. " + text)
        kind = "authentication_error" if status == 401 or code in ("invalid_api_key", "subscription_sharing_invalid_user") else "permission_error" if status == 403 else "not_found_error" if status == 404 or code == "model_not_found" \
            else "rate_limit_error" if status == 429 or "rate_limit" in code else "overloaded_error" if status == 503 or "overloaded" in code or code.endswith("_unavailable") \
            else "api_error" if status >= 500 or code in ("server_error", "internal_error") or not status and not code else "invalid_request_error"
        wrong = ModelError(kind, text, str(error.get("param") or ""), after)
        wrong.code = code
        return wrong

    def adapt(self, e, body):
        if self._adapt(e, body):
            return True
        if self.official() or self.old or self.sure or body.get("both") or str(e).startswith("prompt is too long"):
            return False
        self.old, self.first, body["both"] = True, e, True  # perhaps it only doesn't know Responses, and says so in its own way
        return True

    def _adapt(self, e, body):
        model, text, param = body["model"], str(e).lower(), e.param
        if "encrypted" in text or "encrypted" in getattr(e, "code", ""):  # reasoning of another account or model
            fresh = not body.get("bare")
            body["bare"] = True
            return fresh
        if self.old and any(t in text for t in completions.THOUGHTS) and "effort" not in text:
            fresh, body["bare"] = not body.get("bare"), True
            return fresh
        if "stream_options" in text or "stream_options" in param:
            return self.learn(model, "no usage")
        if "summar" in param or "summar" in text:  # OpenAI only gives these to accounts that it knows
            return self.learn(model, "no summary")
        if "effort" in param or "effort" in text:
            return self.learn(model, "efforts", body["sent"]) if leveled(text + " " + getattr(e, "code", "")) and body.get("sent") else self.learn(model, "no effort")
        if param.startswith("reasoning") or "reasoning" in text:
            return self.learn(model, "no reasoning")
        if "prompt_cache_options" in param or "prompt_cache_options" in text or re.search(r"\bttl\b", text):
            return self.learn(model, "no long cache")
        if param in ("include", "prompt_cache_key"):
            return self.learn(model, "no " + param)
        return False

    # ---------------------------------------------------------------- a request

    def translate(self, body, session):
        model, known = body["model"], self.learned.get(body["model"], {})
        body = self._seen(body)
        if self.old:
            return self._older(body, known)
        out = {"model": model, "instructions": body["system"], "input": items(whole(body["messages"], None if body.get("bare") else body.get("by"), body.get("after", 0)), self.apart), "store": False, "stream": True}
        if body.get("tools"):
            out["tools"] = [{"type": "function", "name": t["name"], "description": t["description"], "parameters": t["input_schema"], "strict": False} for t in body["tools"]]
            if body.get("tool_choice"):
                out["tool_choice"] = body["tool_choice"]["type"]
        if not known.get("no reasoning"):
            effort = None if known.get("no effort") else self.effort(model, body["output_config"]["effort"])
            out["reasoning"] = dict({"effort": effort} if effort else {}, **({} if known.get("no summary") else {"summary": "auto"}))
            if not known.get("no include"):
                out["include"] = ["reasoning.encrypted_content"]
        if session and not known.get("no prompt_cache_key"):
            out["prompt_cache_key"] = session
        if self.keeps and self.cache == "12h" and not body.get("steady") and not known.get("no long cache"):
            out["prompt_cache_options"] = {"ttl": "12h"}
        return out

    def _older(self, body, known):
        out = {"model": body["model"], "messages": completions.turns(whole(body["messages"], None if body.get("bare") else body.get("by"), body.get("after", 0)), body["system"]), "stream": True}
        if not known.get("no usage"):
            out["stream_options"] = {"include_usage": True}
        if body.get("tools"):
            out["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}} for t in body["tools"]]
            if body.get("tool_choice"):
                out["tool_choice"] = body["tool_choice"]["type"]
        effort = None if known.get("no effort") else self.effort(body["model"], body["output_config"]["effort"])
        return dict(out, reasoning_effort=effort) if effort else out

    def once(self, body, session, hold):
        """Until a reply has come from a service, an error can also mean that it has no Responses. Then it's asked through Chat Completions."""
        unsure, began = not self.sure and not self.official(), False
        try:
            for event in self._once(body, session, hold):
                began = self.sure = True
                yield event
        except ModelError as e:
            status = getattr(e, "status", None)
            if began or not unsure:
                raise
            if self.old:
                if self.first and status is not None and status not in CLEAR:  # not there either: what it said first counts
                    first, self.first, self.old = self.first, None, None
                    raise first if status in MISSING else e
                raise
            if status is None or status in CLEAR or e.kind in ("authentication_error", "rate_limit_error", "billing_error", "overloaded_error"):
                raise
            self.old, self.first = True, e
            yield from self.once(body, session, hold)

    def _once(self, body, session, hold):
        if self.old is None:
            has = self.official() or self._has("/responses")
            self.old = None if has is None else not has
        asked = self.translate(body, session)
        old = "messages" in asked  # self.old can change while this one is on its way
        conn, response = self._open("POST", "/chat/completions" if old else "/responses", asked, hold=hold)
        with contextlib.closing(conn):
            if response.status in MISSING and not old and not self.official() and self._has("/responses") is False:
                self.old = True  # it only looked as if it had that, such as while it was starting
                yield from self._once(body, session, hold)
                return
            if response.status != 200:
                raise self._error(response)
            self.old, letters = old, None
            try:
                for event in completions.told(response, self.wrong) if old else self.told(response):
                    if "prompt_cache_options" in asked and event.get("usage"):  # these cost more to write
                        event["usage"]["cache_creation"] = {"long": event["usage"]["cache_creation_input_tokens"]}
                    letters = None if event["type"] == "message_delta" else (letters or 0) + sum(len(v) for k, v in event.get("delta", {}).items() if k != "type")
                    yield event
            except ModelError as e:  # what was read and written until then costs money as well
                e.status = response.status
                if letters is not None and self.paid and not old:
                    e.used = about(asked, letters)
                raise

    def told(self, response):
        """The reply, in the events that Anthropic's API has."""
        kinds, open_now, calls, said = {}, set(), False, {}

        def start(n, item):
            kind = {"reasoning": "thinking", "message": "text", "function_call": "tool_use"}.get(item.get("type"))
            if not kind or n in kinds:
                return []
            kinds[n], said[n] = kind, ""
            open_now.add(n)
            return [{"type": "content_block_start", "index": n, "content_block": {"thinking": {"type": "thinking", "thinking": ""}, "text": {"type": "text", "text": ""},
                                                                                  "tool_use": {"type": "tool_use", "id": item.get("call_id"), "name": item.get("name"), "input": {}}}[kind]}]

        def more(n, text):
            said[n] += text
            field = {"thinking": ("thinking_delta", "thinking"), "text": ("text_delta", "text"), "tool_use": ("input_json_delta", "partial_json")}[kinds[n]]
            return {"type": "content_block_delta", "index": n, "delta": {"type": field[0], field[1]: text}}
        for event in events(response):
            kind, n = event.get("type", ""), event.get("output_index")
            if kind == "response.output_item.added":
                yield from start(n, event["item"])
            elif kind in ("response.output_text.delta", "response.refusal.delta", "response.function_call_arguments.delta") and n in open_now:
                yield more(n, event.get("delta") or "")
            elif kind in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta") and n in open_now:
                yield more(n, event.get("delta") or "")
            elif kind == "response.reasoning_summary_part.added" and n in open_now and said[n]:
                yield more(n, "\n\n")
            elif kind == "response.output_item.done":
                item = event["item"]
                yield from start(n, item)
                if n not in open_now:
                    continue
                full = item.get("arguments") or "" if kinds[n] == "tool_use" else "\n\n".join(s.get("text", "") for s in item.get("summary") or []) if kinds[n] == "thinking" \
                    else "".join(c.get("text") or c.get("refusal") or "" for c in item.get("content") or [])
                if full and not said[n]:  # some services only give it at the end
                    yield more(n, full)
                open_now.discard(n)
                calls = calls or kinds[n] == "tool_use"
                stop = {"type": "content_block_stop", "index": n}
                if kinds[n] == "thinking" and item.get("encrypted_content"):
                    stop["kept"] = {"type": "reasoning", "summary": item.get("summary") or [], "encrypted_content": item["encrypted_content"]}
                elif kinds[n] == "text" and item.get("phase"):
                    stop["phase"] = item["phase"]
                yield stop
            elif kind in ("response.completed", "response.incomplete"):
                done = event.get("response") or {}
                why = (done.get("incomplete_details") or {}).get("reason") if kind == "response.incomplete" else None
                stop = {"content_filter": "refusal"}.get(why, "max_tokens") if why or kind == "response.incomplete" else "tool_use" if calls else "end_turn"
                yield {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": counted(done.get("usage"))}
                yield {"type": "message_stop"}
                return
            elif kind == "response.failed":
                raise self.wrong((event.get("response") or {}).get("error") or {})
            elif kind == "error":
                raise self.wrong(event.get("error") if isinstance(event.get("error"), dict) else event if event.get("message") else {})
        raise ModelError("connection", "The connection ended in the middle of a reply.")

    def ask(self, model, system, text, timeout=60, most=200):
        """most isn't passed on: a plan doesn't take it, and with a key it would count the thinking as well."""
        body = {"model": model, "system": system, "messages": [{"role": "user", "content": [{"type": "text", "text": text}]}], "output_config": {"effort": "low"}}
        said, used, late = "", {}, []
        timer = threading.Timer(timeout, lambda: [late.append(1), *[c() for c in closers]])
        closers = []
        timer.daemon = True
        timer.start()
        try:
            for event in self.stream(body, "", opened=closers.append):
                if event["type"] == "content_block_delta" and event["delta"]["type"] == "text_delta":
                    said += event["delta"]["text"]
                elif event["type"] == "message_delta":
                    used = event["usage"]
        except ModelError as e:
            if late:
                slow = ModelError("timeout_error", "it took too long")
                slow.used = getattr(e, "used", None)
                raise slow
            raise
        finally:
            timer.cancel()
        return said, used

    # ---------------------------------------------------------------- models

    def models(self):
        conn, response = self._open("GET", "/models", timeout=20)
        with contextlib.closing(conn):
            if response.status != 200:
                raise self._error(response)
            found = read(response)
        try:
            names = [m["id"] for m in found["data"]]
        except (KeyError, TypeError):
            raise ModelError("connection", "It answered, but not with a list of models. Is the address right?")
        if not self.official():
            return [dict({"id": m["id"], "name": m.get("name") or m["id"]}, **({"context": window(m)} if window(m) else {})) for m in found["data"]]
        # The list also has models for pictures, speech and search, and dated copies of the same ones.
        chat = [n for n in names if re.match(r"gpt-([5-9]|\d\d)|o\d", n) and not re.search(r"image|audio|realtime|live|transcri|tts|search|embed|instruct|whisper|cyber|rosalind|chat-latest", n)]
        chat = [n for n in chat if not (re.search(r"-\d{4}-\d{2}-\d{2}$", n) and n[:-11] in chat)]
        return [described(n) for n in sorted(chat, key=lambda n: (n.startswith("gpt"), version(n), n), reverse=True)]

    def check(self):
        """Its models, if it has what Qubane needs."""
        models = self.models()
        if not self.official() and self._has("/responses") is False and self._has("/chat/completions") is False:
            raise ModelError("too_old", "This service has models, but neither of OpenAI's ways to talk to them: Responses or Chat Completions. Is the address right?")
        return models


def described(model, name=None):
    """What OpenAI's list doesn't say about a model, for those that are known."""
    out = {"id": model, "name": name or re.sub(r"^Gpt", "GPT", " ".join(w.capitalize() for w in model.split("-"))).replace("GPT ", "GPT-", 1)}
    numbers = version(model)
    if model.startswith("gpt-") and numbers:
        out["context"] = 922000 if numbers[0] >= 6 else 272000  # without the room for the answer
    return out


def items(messages, apart=False):
    """A conversation as the Responses API has it: a flat list, in which calls and results stand on their own.
    apart: results can only be text, so their pictures come right after them, as if you had sent them."""
    out = []
    for m in messages:
        texts = []
        for b in m["content"]:
            if m["role"] == "user" and b["type"] in ("text", "image"):
                texts.append(part(b))
            elif b["type"] == "text":
                out.append(dict({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": b["text"]}]}, **({"phase": b["phase"]} if b.get("phase") else {})))
            elif b["type"] == "kept":
                out.append(b["block"])
            elif b["type"] == "tool_use":
                out.append({"type": "function_call", "call_id": b["id"], "name": b["name"], "arguments": json.dumps(b["input"], ensure_ascii=False)})
            elif b["type"] == "tool_result" and apart and not isinstance(b["content"], str):
                seen = [part(c) for c in b["content"] if c["type"] == "image"]
                out.append({"type": "function_call_output", "call_id": b["tool_use_id"], "output": "\n".join([c["text"] for c in b["content"] if c["type"] == "text"] + (["[The picture follows.]"] if seen else []))})
                texts += [{"type": "input_text", "text": "[From the tool call above:]"}] * bool(seen) + seen
            elif b["type"] == "tool_result":
                out.append({"type": "function_call_output", "call_id": b["tool_use_id"], "output": b["content"] if isinstance(b["content"], str) else [part(c) for c in b["content"]]})
        if texts:
            out.append({"type": "message", "role": "user", "content": texts})
    return out


def part(b):
    return {"type": "input_text", "text": b["text"]} if b["type"] == "text" else {"type": "input_image", "image_url": "data:%s;base64,%s" % (b["source"]["media_type"], b["source"]["data"])}


def counted(usage):
    """The tokens of a reply, by Anthropic's names. OpenAI counts what came from the cache among the input."""
    usage = usage or {}
    details = usage.get("input_tokens_details") or {}
    cached, written = details.get("cached_tokens") or 0, details.get("cache_write_tokens") or 0
    return {"input_tokens": max(0, (usage.get("input_tokens") or 0) - cached - written), "cache_read_input_tokens": cached, "cache_creation_input_tokens": written, "output_tokens": usage.get("output_tokens") or 0}


def about(asked, letters):
    """Roughly what a reply used that broke off, because OpenAI only tells at the end. A token has about four letters, and what was
    there before the last reply comes from the cache."""
    size = lambda value: len(re.sub(r'"data:[^"]*"', '"' + "-" * 4000 + '"', json.dumps(value, ensure_ascii=False))) // 4  # a picture is about a thousand tokens
    new = 1 + max((n for n, i in enumerate(asked["input"]) if i.get("role") == "assistant" or i["type"] in ("function_call", "reasoning")), default=-1)
    first, last = size([asked["instructions"], asked.get("tools"), asked["input"][:new]]), size(asked["input"][new:])
    return {"input_tokens": last if new else first + last, "cache_read_input_tokens": first if new else 0, "output_tokens": letters // 4}


# ---------------------------------------------------------------- with a plan, after signing in

class SignedIn(OpenAI):
    """What the connections have in common that you sign in to: the tokens, which are kept in a file and renewed by themselves."""
    paid, keeps = False, False
    issuer = resource = token_path = ""
    over = ("invalid_grant",)  # the errors after which only signing in again helps
    renew_with = {}

    def __init__(self, settings):
        super().__init__(settings)
        self.file = os.path.join(settings.data, self.id + ".json")
        self.lock, self.on_change = threading.RLock(), lambda: None
        try:
            with open(self.file, encoding="utf-8") as f:
                self.have = json.load(f)
        except (OSError, ValueError):
            self.have = {}

    def _save(self, **values):
        with self.lock:
            self.have = {k: v for k, v in dict(self.have, **values).items() if v is not None}
            with open(os.open(self.file + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                json.dump(self.have, f)
            os.replace(self.file + ".new", self.file)

    def connected(self):
        return bool(self.have.get("refresh_token") or self.have.get("access_token"))

    def account(self):
        return self.have.get("email", "") if self.connected() else ""

    def official(self):
        return True

    @property
    def again(self):
        return "%s's sign-in is over. Sign in again in Settings, under Connections." % self.name

    def explain(self, e):
        return str(e) if e.kind == "authentication_error" else super().explain(e)

    def _token(self, form, path=""):
        url = path if "://" in path else self.issuer + (path or self.token_path)
        conn, response = ask(url, "POST", {"content-type": "application/x-www-form-urlencoded", "accept": "application/json"}, urllib.parse.urlencode(form).encode(), 30)
        with contextlib.closing(conn):
            answer = raw(response, 1 << 20)
            try:
                got = json.loads(answer or b"{}")
            except ValueError:
                got = {}
            if response.status != 200 or not isinstance(got, dict):
                error = got.get("error") if isinstance(got, dict) else None
                code = str((error.get("code") or error.get("type")) if isinstance(error, dict) else error or "")
                text = error.get("message") if isinstance(error, dict) else got.get("error_description") if isinstance(got, dict) else None
                raise ModelError(code or ("api_error" if response.status >= 500 else "refused"), text or code or "status %d" % response.status)
            return got

    def _keep(self, got):
        if not got.get("access_token"):
            raise ModelError("api_error", self.name + "'s answer wasn't complete.")
        self._save(access_token=got["access_token"], refresh_token=got.get("refresh_token") or self.have.get("refresh_token"), until=time.time() + (got.get("expires_in") or 3600))

    def token(self, used=None):
        """A token that is still good. used: one that was just refused."""
        with self.lock:  # each refresh ends the token before it, so only one at a time
            if not self.connected():
                raise ModelError("authentication_error", self.again)
            if self.have["access_token"] != used and time.time() < self.have.get("until", 0) - 300:
                return self.have["access_token"]
            try:
                if not self.have.get("refresh_token"):
                    raise ModelError("invalid_grant", "")
                self._keep(self._token(dict({"grant_type": "refresh_token", "client_id": self.have["client_id"], "refresh_token": self.have["refresh_token"]}, **self.renew_with)))
            except ModelError as e:
                if e.kind in self.over:
                    self._save(access_token=None, refresh_token=None)
                    threading.Thread(target=self.on_change, daemon=True).start()
                    raise ModelError("authentication_error", self.again)
                if self.have["access_token"] != used and time.time() < self.have.get("until", 0) - 30:  # not reachable for a moment
                    return self.have["access_token"]
                raise ModelError(e.kind if e.kind in ("connection", "api_error", "permission_error") else "api_error", str(e))
            return self.have["access_token"]

    def sign_out(self):
        """Returns whether the other side confirmed that the sign-in is over."""
        with self.lock:
            token, client = self.have.get("refresh_token"), self.have.get("client_id")
            self._save(access_token=None, refresh_token=None, until=None)
        if not token:
            return True
        with contextlib.suppress(ModelError, KeyError, TypeError):
            conn, response = ask(self.issuer + "/.well-known/openid-configuration", "GET", {}, timeout=15)
            with contextlib.closing(conn):
                where = read(response)["revocation_endpoint"]
            if urllib.parse.urlsplit(where).netloc == urllib.parse.urlsplit(self.issuer).netloc:
                self._token({"token": token, "token_type_hint": "refresh_token", "client_id": client}, where)
                return True
        return False

    # -- requests

    def headers(self, body):
        """What this service wants to have beside the token."""
        return {}

    def _refused(self, response):
        """Was it the token that wasn't accepted?"""
        return response.status == 401

    def _open(self, method, path, body=None, timeout=600, hold=None):
        token = self.token()
        for last in (False, True):
            conn, response = ask(self.resource + path, method, dict(self.headers(body), authorization="Bearer " + token), body, timeout, hold=hold)
            if not self._refused(response) or last:
                return conn, response
            conn.close()
            token = self.token(used=token)


ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN = "chatgpt.tokens.use.direct"


class ChatGPT(SignedIn):
    id, name = "chatgpt", "ChatGPT"
    issuer, resource, token_path = ISSUER, RESOURCE, "/api/accounts/oauth/token"
    over = ("invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired", "refresh_token_invalidated", "refresh_token_reused")
    waiting = None  # while you sign in

    @property
    def renew_with(self):
        return {"resource": self.resource}

    def identity(self):
        return self.have.get("client_id"), self.have.get("sub")

    # -- signing in

    def sign_in(self, back, other=False):
        """The address of ChatGPT's page for it. back: where it sends you afterwards, always with 127.0.0.1. other: with
        another account than last time, for which Qubane registers anew."""
        if not self.have.get("host"):
            self._save(host="urn:uuid:" + str(uuid.uuid4()))
        client, proof = None if other else self.have.get("client_id"), secrets.token_urlsafe(48)
        self.waiting = {"state": secrets.token_urlsafe(24), "nonce": secrets.token_urlsafe(24), "proof": proof, "back": back, "client": client, "at": time.time()}
        ask_for = {"client_id": client or "dynamic_agent_client", "ext_agent_host_id": self.have["host"], "response_type": "code", "redirect_uri": back, "scope": SCOPES, "resource": self.resource,
                   "state": self.waiting["state"], "nonce": self.waiting["nonce"], "code_challenge_method": "S256",
                   "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(proof.encode()).digest()).decode().rstrip("=")}
        if not client:
            ask_for["agent_name_hint"] = "Qubane"
        elif self.have.get("email"):
            ask_for["login_hint"] = self.have["email"]
        if self.have.get("no_plan") and client:
            ask_for["prompt"] = "consent"
        return self.issuer + "/api/accounts/authorize?" + urllib.parse.urlencode(ask_for)

    def signed_in(self, query):
        """You come back from ChatGPT's page."""
        given = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
        with self.lock:
            waiting = self.waiting
            if not waiting or not secrets.compare_digest(given.get("state", "").encode(), waiting["state"].encode()) or time.time() - waiting["at"] > 1800:
                raise ValueError("This sign-in isn't open any more. Start it again in Qubane.")
            self.waiting = None
        if given.get("error"):
            raise ValueError("ChatGPT didn't sign you in: %s" % (given.get("error_description") or {"access_denied": "you didn't allow it."}.get(given["error"], given["error"])))
        client = given.get("client_id") or waiting["client"]
        if not client or not given.get("code") or waiting["client"] and client != waiting["client"]:
            raise ValueError("ChatGPT's answer wasn't complete. Start the sign-in again in Qubane.")
        try:
            got = self._token({"grant_type": "authorization_code", "client_id": client, "code": given["code"], "code_verifier": waiting["proof"], "redirect_uri": waiting["back"], "resource": self.resource})
        except ModelError as e:
            raise ValueError("ChatGPT didn't finish the sign-in: %s. Start it again in Qubane." % str(e).rstrip("."))
        who = self._who(got.get("id_token"), client, waiting["nonce"])
        if waiting["client"] and self.have.get("sub") and who["sub"] != self.have["sub"]:
            raise ValueError("That is another account than last time. To change to it, choose \"Use another account\" in Qubane.")
        granted = str(got.get("scope") or given.get("scope") or "").split()
        self._save(client_id=client, email=who.get("email"), sub=who["sub"], no_plan=None if PLAN in granted else True)
        if PLAN not in granted:
            raise ValueError("You're signed in, but Qubane may not use your ChatGPT plan. Sign in again, and allow that.")
        try:
            self._keep(got)
        except ModelError as e:
            raise ValueError("%s Start the sign-in again in Qubane." % e)
        return "ChatGPT"

    def _who(self, token, client, nonce):
        """Who signed in. The token comes straight from OpenAI over an encrypted connection, so its signature adds nothing."""
        try:
            raw = token.split(".")[1]
            who = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
            fits = who["iss"] == self.issuer and client in ([who["aud"]] if isinstance(who["aud"], str) else who["aud"]) and who["exp"] > time.time() - 60 and who["nonce"] == nonce and who["sub"]
        except (AttributeError, IndexError, ValueError, KeyError, TypeError):
            fits = False
        if not fits:
            raise ValueError("ChatGPT's answer doesn't belong to this sign-in. Start it again in Qubane.")
        return who

    def wrong(self, error, status=0, after=None):
        e = super().wrong(error, status, after)
        return ModelError("authentication_error", "ChatGPT didn't accept the sign-in: %s. Sign in again in Settings, under Connections." % str(e).rstrip(".")) if e.kind == "authentication_error" else e

    def models(self):
        conn, response = self._open("GET", "/models", timeout=20)
        with contextlib.closing(conn):
            if response.status != 200:
                raise self._error(response)
            found = read(response)
        try:
            out = []
            for m in found.get("models") or []:
                if m.get("visibility") == "list":
                    d = described(m["slug"], m.get("display_name"))
                    if isinstance(m.get("context_window"), int) and m["context_window"] > 0:
                        d["context"] = m["context_window"] * 87 // 100  # the answer has to fit as well
                    efforts = [r.get("effort") if isinstance(r, dict) else r for r in m.get("supported_reasoning_levels") or []]
                    if any(r in EFFORTS for r in efforts):
                        d["efforts"] = [r for r in EFFORTS if r in efforts]
                    out.append(d)
            return out
        except (KeyError, TypeError, AttributeError):
            raise ModelError("connection", "ChatGPT answered, but not with a list of models.")
