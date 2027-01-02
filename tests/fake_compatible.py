"""Stand-ins for the services that work "like OpenAI", each with what is different about it. One server has them all, by their paths:

    c = FakeCompatible()            or FakeCompatible(port=9003)
    c.at("llamacpp")                the address to give to Qubane, such as http://127.0.0.1:9003/llamacpp/v1

    Without a key: ollama, lmstudio, lmstudio-old (without Responses), llamacpp, vllm and cloudflare. With the key "key": litellm, openrouter, groq,
    mistral, deepseek, deepseek-chat (without Responses), together and gemini. What each does is in its class below, with where it was found.

Answers are what the messages say (tests/directions.py). An error gets the form that this service has. "!error" knows two more kinds, for which
the words and the status are the service's own: "!error 400 full" when the conversation is too long, and "!error 400 pictures" when the model
can't see. Without directions, models refuse what they really can't do: each service has one that sees and thinks, and one that doesn't.

Set here, or while it runs at c.url/stand-in?room=20000 :

    room    tokens that every model takes in, instead of its own number
    pace    seconds between the pieces of a reply
    trouble down or busy: every service refuses with that, in its own form

"!refuse" ends with "content_filter" at those that filter. At the others it's the model that declines, in its own words. "!redacted" is only something at OpenRouter:
the others don't hide reasoning, or don't show that there was any. c.switches has the troubles for a page with buttons.

c.requests has what came in: {"kind": name, "path": path, "body": body}. c.no has what was refused: (name, status, body)."""

import json
import re
import secrets
import time
import urllib.parse

from tests import directions
from tests.fake_openai import DECLINED, Stand, Talk, bridge, counted, events, length, pieces, said_in, turns, used

HTML = "<!DOCTYPE html>\n<html lang=\"en\"><head><title>%s</title></head><body><h1>%s</h1></body></html>"


def chat_turns(messages):
    """The messages of Chat Completions, as directions.reply wants them."""
    out = []
    for n, m in enumerate(messages):
        if m["role"] in ("system", "developer") or bridge(messages[n - 1:n + 2], lambda m: m["role"], "tool"):
            continue
        if m["role"] == "assistant":
            out.append(("assistant", ""))
        elif isinstance(m["content"], str):
            out.append(("result" if m["role"] == "tool" else "user", said_in(m["content"])))
        else:
            out += [("result" if m["role"] == "tool" else "user", said_in(c["text"])) for c in m["content"] if c["type"] == "text"]
    return out


class No(Exception):
    """A service refuses. raw: a page instead of JSON."""

    def __init__(self, status, body, raw=None, **headers):
        super().__init__(status, body)
        self.status, self.body, self.raw, self.headers = status, body, raw, headers


class Kind:
    """One service. This is what most of them do; the classes below only have the differences."""
    base, key = "/v1", False
    responses = None             # how its Responses API differs, for fake_openai's events(). None: it has none
    thought = "reasoning_content"
    hello = {"role": "assistant", "content": ""}  # how a reply begins, or None
    whole, index = False, "own"  # do calls come in one piece? Their index: own, same or none
    usage = "after"              # in a chunk of its own when it's asked for, or last, in the chunk with the reason
    comments, done = (), True    # lines that a stream begins with. Does [DONE] come at the end?
    stops = False                # does a reply with calls end like any other?
    kinds = {"rate_limit_error": 429, "overloaded_error": 503, "api_error": 500, "authentication_error": 401, "billing_error": 402, "not_found_error": 404, "invalid_request_error": 400}
    filters = False              # does it stop the model by itself?
    models = {}                  # what each can: {"room": tokens, "sees", "thinks", "tools"}

    def __init__(self, fake):
        self.fake = fake

    # -- lists and errors

    def listed(self, name, can):
        return {"id": name, "object": "model", "created": 1780000000, "owned_by": "x"}

    def list(self):
        return {"object": "list", "data": [self.listed(name, can) for name, can in self.models.items()]}

    def error(self, status, kind, said, param=None):
        return {"error": {"message": said, "type": kind, "param": param, "code": None}}

    def no(self, status, kind, said, param=None, **headers):
        return No(status, self.error(status, kind, said, param), **headers)

    def unknown(self, method, path):
        return No(404, {"detail": "Not Found"})

    def keyless(self):
        return self.no(401, "authentication_error", "Invalid API key")

    def full(self, n, room):
        return self.no(400, "invalid_request_error", "This model's maximum context length is %d tokens. However, your messages resulted in %d tokens." % (room, n), "messages")

    def blind(self, model):
        return self.no(400, "invalid_request_error", "%s does not support image input." % model)

    def broken(self, said):
        """The lines with which a stream ends when something breaks."""
        yield self.line(self.error(500, "api_error", said))

    def broken_response(self, said, head, number):
        yield {"type": "response.failed", "sequence_number": number(), "response": dict(head, status="failed", error={"code": "server_error", "message": said})}

    # -- requests

    def check(self, body, can, responses):
        """What this one refuses beside what all do."""

    def answer(self, method, path, key, body):
        """The answer to a request: something for JSON, or a stream. Raises No."""
        if self.key and key != "key":
            raise self.keyless()
        if self.fake.trouble:
            raise self.no(503, "overloaded_error", "The service is overloaded or not ready yet") if self.fake.trouble == "down" else self.no(429, "rate_limit_error", "Too many requests", retry_after=20)
        if method == "GET" and path == "/models":
            return self.list()
        responses = path == "/responses" and self.responses is not None
        if method != "POST" or not responses and path != "/chat/completions":
            raise self.unknown(method, self.base + path)
        if not body:
            raise self.empty(responses)
        model = body.get("model")
        if model not in self.models:
            raise self.missing(model)
        can, said = self.models[model], json.dumps(body.get("input" if responses else "messages"))
        self.check(body, can, responses)
        self.check_items(body["input"]) if responses else self.check_messages(body["messages"])
        if ('"input_image"' in said or '"image_url"' in said) and not can.get("sees"):
            raise self.blind(model)
        room = self.fake.room or can["room"]
        if counted(body) > room:
            raise self.full(counted(body), room)
        system = body.get("instructions") or "" if responses else "".join(m["content"] for m in body["messages"] if m["role"] in ("system", "developer"))
        blocks = directions.reply(turns(body["input"]) if responses else chat_turns(body["messages"])) if body.get("tools") else [("text", "A fitting title" if "title" in system else "It costs 42 euros.")]
        if not can.get("thinks"):
            blocks = [b for b in blocks if b[0] != "think"] or [("text", "Done.")]
        return blocks, (self.respond if responses else self.chat)(blocks, body)

    def missing(self, model):
        return self.no(404, "not_found_error", "The model `%s` does not exist." % model, "model")

    def empty(self, responses):
        return self.no(400, "invalid_request_error", "Missing required parameter: '%s'." % ("model" if responses else "messages"))

    def refusal(self, status, kind, said, options, model):
        """An error that a message asks for."""
        if kind == "full":
            room = self.fake.room or self.models[model]["room"]
            return self.full(room + 1000, room)
        if kind == "pictures":
            return self.blind(model)
        return self.no(self.kinds.get(kind, status) if status == 529 else status, kind, said, **({"retry_after": options["after"]} if "after" in options else {}))

    def check_items(self, items):
        calls = {}
        for i in items:
            if i["type"] == "function_call":
                calls[i["call_id"]] = False
            elif i["type"] == "function_call_output":
                if calls.get(i["call_id"]) is not False:
                    raise self.no(400, "invalid_request_error", "No tool call found for %s" % i["call_id"])
                calls[i["call_id"]] = True
        if not all(calls.values()):
            raise self.no(400, "invalid_request_error", "A tool call has no output")

    def check_messages(self, messages):
        """Every call has its result right behind it, and nothing is empty."""
        waiting = []
        for m in messages:
            if m["role"] not in ("system", "user", "assistant", "tool"):  # developer is only OpenAI's
                raise self.no(400, "invalid_request_error", "Unknown role: %s" % m["role"])
            if waiting and m["role"] != "tool":
                raise self.no(400, "invalid_request_error", "An assistant message with 'tool_calls' must be followed by tool messages responding to each 'tool_call_id'.")
            if m["role"] == "tool":
                if m["tool_call_id"] not in waiting:
                    raise self.no(400, "invalid_request_error", "Messages with role 'tool' must be a response to a preceding message with 'tool_calls'.")
                waiting.remove(m["tool_call_id"])
            for c in m.get("tool_calls") or ():
                json.loads(c["function"]["arguments"])
                waiting.append(c["id"])
            if not m.get("content") and not m.get("tool_calls"):
                raise self.no(400, "invalid_request_error", "A message is empty")

    # -- replies

    def respond(self, blocks, body):
        yield from self.comments
        yield from events(blocks, body, used(body, blocks), self.broken_response, **self.responses, policies={} if self.filters else None)

    def line(self, data):
        return "data: %s\n\n" % json.dumps(data)

    def new_id(self):
        return "call_" + secrets.token_hex(12)

    def thinking(self, text):
        return [{self.thought: p} for p in pieces(text, 9)]

    def redacted(self):
        return []

    def texts(self, text, thought):
        return [{"content": p} for p in pieces(text, 9)]

    def calls(self, n, name, arguments):
        """The deltas of one call. n: how many came before it in this reply."""
        at = {"own": {"index": n}, "same": {"index": 0}, "none": {}}[self.index]
        first = lambda raw: {"tool_calls": [dict(at, id=self.new_id(), type="function", function={"name": name, "arguments": raw})]}
        return [first(arguments)] if self.whole else [first("")] + [{"tool_calls": [dict(at, function={"arguments": p})]} for p in pieces(arguments, 9)]

    def tokens(self, body, blocks):
        n, m = counted(body), length(blocks)
        return {"prompt_tokens": n, "completion_tokens": m, "total_tokens": n + m, "prompt_tokens_details": {"cached_tokens": n * 6 // 10 if len(body["messages"]) > 2 else 0}}

    def chat(self, blocks, body):
        base, thought, n = {"id": "chatcmpl-" + secrets.token_hex(12), "object": "chat.completion.chunk", "created": int(time.time()), "model": body["model"]}, False, 0
        chunk = lambda delta, why=None, **more: self.line(dict(base, choices=[{"index": 0, "delta": delta, "finish_reason": why}], **more))
        yield from self.comments
        if self.hello is not None:
            yield chunk(self.hello)
        why = "stop"
        for block in blocks:
            if block[0] in ("wait", "cut"):
                yield block
            elif block[0] in ("break", "error"):
                yield from self.broken(block[1] if block[0] == "break" else block[3])
                return
            elif block[0] == "limit" or block[0] == "refuse" and self.filters:
                why = "length" if block[0] == "limit" else "content_filter"
                break
            elif block[0] == "redacted":
                for d in self.redacted():
                    yield chunk(d)
            else:
                block = ("text", DECLINED) if block[0] == "refuse" else block
                deltas = self.thinking(block[1]) if block[0] == "think" else self.texts(block[1], thought) if block[0] == "text" else self.calls(n, block[1], json.dumps(block[2]))
                thought, n, why = thought or block[0] == "think", n + (block[0] == "tool"), "tool_calls" if (n or block[0] == "tool") and not self.stops else "stop"
                for d in deltas:
                    yield chunk(d)
        usage = self.tokens(body, blocks)
        yield chunk({}, why, **({"usage": usage} if self.usage == "last" else {}))
        if self.usage == "after" and (body.get("stream_options") or {}).get("include_usage"):
            yield self.line(dict(base, choices=[], usage=usage))
        if self.done:
            yield "data: [DONE]\n\n"


# ---------------------------------------------------------------- on your own PC

class Ollama(Kind):
    """ollama/ollama: openai/openai.go, openai/responses.go, middleware/openai.go, server/routes.go. A conversation that is too long is cut
    without a word, and a reply that got too long is "completed" in Responses. Models that can't think refuse an effort only in Chat Completions."""
    base, thought, whole, index = "/ollama/v1", "reasoning", True, "same"
    responses = {"seal": lambda text: text, "whole": True, "limit": "response.completed", "phases": False}
    models = {"qwen3.5:9b": {"room": 10 ** 9, "sees": True, "thinks": True, "tools": True}, "llama3.2:3b": {"room": 10 ** 9, "tools": True}, "gemma3:4b": {"room": 10 ** 9}}

    def listed(self, name, can):
        return {"id": name, "object": "model", "created": 1780000000, "owned_by": "library"}

    def error(self, status, kind, said, param=None):
        return {"error": {"message": said, "type": {400: "invalid_request_error", 404: "not_found_error"}.get(status, "api_error"), "param": None, "code": None}}

    def unknown(self, method, path):
        return No(404, None, "404 page not found")

    def missing(self, model):
        return self.no(404, "", "model '%s' not found" % model)

    def empty(self, responses):
        return self.no(400, "", "model is required" if responses else "[] is too short - 'messages'")

    def full(self, n, room):
        return self.no(400, "", "prompt too long; exceeded max context length by %d tokens" % (n - room))

    def blind(self, model):  # these words aren't confirmed
        return self.no(500, "", "this model is missing data required for image input")

    def check(self, body, can, responses):
        effort = (body.get("reasoning") or {}).get("effort") if responses else body.get("reasoning_effort")
        if effort not in (None, "none", "minimal", "low", "medium", "high", "xhigh", "ultra", "max"):
            raise self.no(400, "", 'invalid reasoning value: "%s" (must be "minimal", "low", "medium", "high", "xhigh", "ultra", "max", or "none")' % effort)
        if effort not in (None, "none") and not can.get("thinks") and not responses:
            raise self.no(400, "", '"%s" does not support thinking' % body["model"])
        if body.get("tools") and not can.get("tools"):
            raise self.no(400, "", "registry.ollama.ai/library/%s does not support tools" % body["model"])

    def broken(self, said):
        yield self.line(self.error(500, "", said))
        yield "data: [DONE]\n\n"


class LMStudio(Kind):
    """LM Studio isn't open. From its docs (developer/openai-compat), its bug tracker (#618: it answers 200 for paths that it doesn't have) and what
    pi-mono, openclaw and opencode know of its errors. The reasoning stands in the text, unless a setting puts it apart."""
    base = "/lmstudio/v1"
    responses = {"thoughts": "text", "seal": None, "phases": False}
    models = {"qwen/qwen3.5-9b": {"room": 32768, "sees": True, "thinks": True}, "openai/gpt-oss-20b": {"room": 32768}}

    def listed(self, name, can):
        return {"id": name, "object": "model", "owned_by": "organization_owner"}

    def error(self, status, kind, said, param=None):
        return {"error": said}

    def unknown(self, method, path):
        return No(200, {"error": "Unexpected endpoint or method. (%s %s)" % (method, path[path.index("/v1"):])})

    def full(self, n, room):
        return self.no(400, "", "The number of tokens to keep from the initial prompt is greater than the context length (n_keep: %d>= n_ctx: %d). Try to load the model with a larger context length, or provide a shorter input" % (n, room))

    def blind(self, model):
        return self.no(400, "", "Model does not support images. Please use a model that does.")

    def broken(self, said):
        yield "event: error\n" + self.line({"error": {"message": said}})

    def thinking(self, text):
        return [{"content": p} for p in pieces("<think>\n%s\n</think>\n\n" % text, 5)]


class OldLMStudio(LMStudio):
    """Before 0.3.29 it had no Responses, but answered 200 for it."""
    base, responses = "/lmstudio-old/v1", None


class LlamaCpp(Kind):
    """ggml-org/llama.cpp, tools/server: server-chat.cpp (Responses), server-task.cpp (streams), server-common.cpp and server.cpp (errors). A picture for a
    model that can't see is a runtime_error, and so a 500. An error in the middle is {"error"} without a type, in Responses as well."""
    base = "/llamacpp/v1"
    responses = {"thoughts": "text", "seal": lambda text: "", "phases": False, "call": lambda: "call_" + secrets.token_urlsafe(24).replace("-", "a").replace("_", "b")}
    comments = (":\n\n",)
    models = {"Qwen3.5-9B-Q4_K_M.gguf": {"room": 32768, "thinks": True}, "Qwen3.5-VL-9B-Q4_K_M.gguf": {"room": 32768, "sees": True, "thinks": True}}

    def listed(self, name, can):
        room = self.fake.room or can["room"]
        return {"id": name, "aliases": [], "tags": [], "object": "model", "created": int(time.time()), "owned_by": "llamacpp", "architecture": {"input_modalities": ["text"] + ["image"] * bool(can.get("sees")), "output_modalities": ["text"]},
                "meta": {"vocab_type": 2, "n_vocab": 151936, "n_ctx": room, "n_ctx_train": 262144, "n_embd": 4096, "n_params": 9 * 10 ** 9, "size": 5 * 10 ** 9}}

    def list(self):
        return dict(super().list(), models=[{"name": name, "model": name, "modified_at": "", "size": "", "digest": "", "type": "model"} for name in self.models])

    def error(self, status, kind, said, param=None):
        types = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error", 404: "not_found_error", 501: "not_supported_error", 503: "unavailable_error"}
        return {"error": {"code": status, "message": said, "type": types.get(status, "server_error")}}

    def unknown(self, method, path):
        return self.no(404, "", "File Not Found")

    def empty(self, responses):
        return self.no(400, "", "'input' is required" if responses else "'messages' is required")

    def full(self, n, room):
        said = "request (%d tokens) exceeds the available context size (%d tokens), try increasing it" % (n, room)
        return No(400, {"error": {"code": 400, "message": said, "type": "exceed_context_size_error", "n_prompt_tokens": n, "n_ctx": room}})

    def blind(self, model):
        return self.no(500, "", "image input is not supported - hint: if this is unexpected, you may need to provide the mmproj")

    def check_items(self, items):
        super().check_items(items)
        for i in items:
            if i["type"] == "reasoning" and not i.get("content"):
                raise self.no(400, "", "item['content'] is not an array")

    def respond(self, blocks, body):
        for e in super().respond(blocks, body):
            if isinstance(e, dict):
                e.pop("sequence_number")
            yield e

    def broken_response(self, said, head, number):
        yield self.line(self.error(500, "", said))


class VLLM(Kind):
    """vllm-project/vllm: entrypoints/openai (chat_completion, responses), entrypoints/serve/exception_handling, multimodal/processing/context.py.
    With what counts tokens for it, the words about too many are in renderers/params.py."""
    base, thought = "/vllm/v1", "reasoning"
    responses = {"thoughts": "text", "seal": None, "phases": False}
    models = {"Qwen/Qwen3.5-35B-A3B": {"room": 65536, "sees": True, "thinks": True}, "mistralai/Devstral-2-24B": {"room": 65536}}

    def listed(self, name, can):
        return {"id": name, "object": "model", "created": int(time.time()), "owned_by": "vllm", "root": name, "parent": None, "max_model_len": self.fake.room or can["room"], "permission": []}

    def error(self, status, kind, said, param=None):
        return {"error": {"message": said, "type": {400: "BadRequestError", 404: "NotFoundError", 503: "ServiceUnavailableError"}.get(status, "InternalServerError"), "param": param, "code": status}}

    def unknown(self, method, path):
        return No(404, {"error": {"message": "Not Found", "type": "Not Found", "param": None, "code": 404}})

    def full(self, n, room):
        return self.no(400, "", "This model's maximum context length is %d tokens. However, your prompt contains %d input tokens, which exceeds this limit even without any output tokens. Please reduce the length of the input prompt." % (room, n), "input_tokens")

    def blind(self, model):
        return self.no(400, "", "At most 0 image(s) may be provided in one prompt.", "image")

    def new_id(self):
        return "chatcmpl-tool-" + secrets.token_hex(8)

    def broken(self, said):
        yield self.line(self.error(500, "", said))
        yield "data: [DONE]\n\n"

    def broken_response(self, said, head, number):
        """responses/serving.py wants to send the error as an event, but it has no type and doesn't fit. So the stream just ends."""
        yield ("cut",)


class LiteLLM(Kind):
    """BerriAI/litellm: proxy/_types.py (ProxyException), proxy/proxy_server.py, exceptions.py, and litellm_core_utils/prompt_templates/factory.py: it puts
    the signature of Gemini's thoughts behind the id of a call, which makes ids of hundreds of letters."""
    base, key, filters = "/litellm/v1", True, True
    responses = {"seal": None, "phases": False, "call": lambda: "call_%s__thought__%s" % (secrets.token_hex(14), secrets.token_hex(200))}
    models = {"gemini-3-pro": {"room": 1048576, "sees": True, "thinks": True}, "small": {"room": 128000}}

    def listed(self, name, can):
        return {"id": name, "object": "model", "created": 1677610602, "owned_by": "openai"}

    def error(self, status, kind, said, param=None):
        name = {400: "BadRequestError", 401: "AuthenticationError", 404: "NotFoundError", 429: "RateLimitError", 500: "InternalServerError", 503: "ServiceUnavailableError"}.get(status, "APIError")
        return {"error": {"message": "litellm.%s: %s: GeminiException - %s" % (name, name, said), "type": {400: "invalid_request_error", 429: "throttling_error"}.get(status), "param": param, "code": str(status)}}

    def keyless(self):
        return No(401, {"error": {"message": "Authentication Error, No api key passed in.", "type": "auth_error", "param": "None", "code": "401"}})

    def missing(self, model):
        return No(400, {"error": {"message": "/chat/completions: Invalid model name passed in model=%s. Call `/v1/models` to view available models for your key." % model, "type": "invalid_request_error", "param": "model", "code": "400"}})

    def full(self, n, room):
        return self.no(400, "", "litellm.ContextWindowExceededError: The input token count (%d) exceeds the maximum number of tokens allowed (%d)." % (n, room))

    def broken_response(self, said, head, number):
        yield {"type": "error", "sequence_number": number(), "error": {"type": "server_error", "code": "500", "message": said, "param": None}}


# ---------------------------------------------------------------- companies

class OpenRouter(Kind):
    """OpenRouterTeam/ai-sdk-provider (src/chat, src/schemas) and https://openrouter.ai/docs/api/reference/errors-and-debugging: numbers as codes, comments while
    it waits, reasoning_details beside reasoning, and in the middle an error beside choices whose reason is "error"."""
    base, key, thought, filters = "/openrouter/api/v1", True, "reasoning", True
    comments = (": OPENROUTER PROCESSING\n\n", ": OPENROUTER PROCESSING\n\n")
    responses = {}
    models = {"anthropic/claude-sonnet-5.6": {"room": 1000000, "sees": True, "thinks": True}, "deepseek/deepseek-v4": {"room": 163840}}

    def listed(self, name, can):
        return {"id": name, "canonical_slug": name, "name": name.split("/")[1].replace("-", " ").title(), "created": 1780000000, "description": "", "context_length": self.fake.room or can["room"],
                "architecture": {"modality": "text->text", "input_modalities": ["text"] + ["image"] * bool(can.get("sees")), "output_modalities": ["text"], "tokenizer": "Other"},
                "pricing": {"prompt": "0.000003", "completion": "0.000015"}, "top_provider": {"context_length": can["room"], "max_completion_tokens": 64000, "is_moderated": False}, "supported_parameters": ["reasoning", "tools"],
                **({"reasoning": {"supported_efforts": ["max", "xhigh", "high", "medium", "low"], "mandatory": True}} if can.get("thinks") else {})}

    def list(self):
        return {"data": super().list()["data"]}

    def error(self, status, kind, said, param=None):
        return {"error": {"code": status, "message": said, "metadata": {"error_type": {429: "rate_limit_exceeded", 503: "provider_overloaded"}.get(status, "invalid_request"), "provider_name": "Anthropic"}}, "user_id": "user_x"}

    def unknown(self, method, path):
        return No(404, None, HTML % ("Not Found | OpenRouter", "404"))

    def keyless(self):
        return No(401, {"error": {"message": "No cookie auth credentials found", "code": 401}})

    def missing(self, model):
        return No(400, {"error": {"message": "%s is not a valid model ID" % model, "code": 400}, "user_id": "user_x"})

    def full(self, n, room):
        return self.no(400, "", "This endpoint's maximum context length is %d tokens. However, you requested about %d tokens (%d of text input). Please reduce the length of either one, or use the \"middle-out\" transform to compress your prompt automatically." % (room, n, n))

    def blind(self, model):
        return No(404, {"error": {"message": "No endpoints found that support image input", "code": 404}})

    def thinking(self, text):
        return [{"content": "", "role": "assistant", "reasoning": p, "reasoning_details": [{"type": "reasoning.text", "text": p, "format": "anthropic-claude-v1", "index": 0}]} for p in pieces(text, 9)] \
            + [{"content": "", "role": "assistant", "reasoning_details": [{"type": "reasoning.text", "signature": "sig" * 40, "format": "anthropic-claude-v1", "index": 0}]}]

    def redacted(self):
        return [{"content": "", "role": "assistant", "reasoning": None, "reasoning_details": [{"type": "reasoning.encrypted", "data": "secret " * 9, "format": "anthropic-claude-v1", "index": 0}]}]

    def broken(self, said):
        yield self.line({"id": "gen-1", "object": "chat.completion.chunk", "created": int(time.time()), "model": "x", "provider": "Anthropic", "error": {"code": 502, "message": said, "metadata": {"error_type": "provider_unavailable"}},
                         "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "error", "native_finish_reason": "error"}]})


class Groq(Kind):
    """vercel/ai (packages/groq, with recorded streams) and https://console.groq.com/docs/responses-api, which says what its Responses doesn't take.
    How it says no to that isn't known. The usage stands in the last chunk, and once more in x_groq."""
    base, key, thought, whole, usage = "/groq/openai/v1", True, "reasoning", True, "last"
    responses = {"thoughts": "text", "seal": None, "phases": False}
    models = {"qwen/qwen3.8-27b": {"room": 131072, "sees": True, "thinks": True}, "llama-3.3-70b-versatile": {"room": 131072}}

    def listed(self, name, can):
        return {"id": name, "object": "model", "created": 1780000000, "owned_by": "Groq", "active": True, "context_window": self.fake.room or can["room"], "public_apps": None, "max_completion_tokens": 32768}

    def error(self, status, kind, said, param=None):
        code = {"rate_limit_error": "rate_limit_exceeded", "authentication_error": "invalid_api_key"}.get(kind)
        return {"error": dict({"message": said, "type": {429: "tokens"}.get(status, "invalid_request_error" if status < 500 else "internal_server_error")}, **({"param": param} if param else {}), **({"code": code} if code else {}))}

    def unknown(self, method, path):
        return No(404, {"error": {"message": "Unknown request URL: %s %s. Please check the URL for typos, or see the docs at https://console.groq.com/docs/" % (method, path[len("/groq"):]), "type": "invalid_request_error", "code": "unknown_url"}})

    def full(self, n, room):
        return No(400, {"error": {"message": "Please reduce the length of the messages or completion.", "type": "invalid_request_error", "param": "messages", "code": "context_length_exceeded"}})

    def blind(self, model):
        return self.no(400, "", "messages[1].content must be a string")  # these words aren't confirmed

    def check(self, body, can, responses):
        for name in ("include", "prompt_cache_key", "previous_response_id", "truncation", "safety_identifier", "prompt") if responses else ():
            if name in body:
                raise self.no(400, "", "`%s` is not supported" % name, name)
        effort = (body.get("reasoning") or {}).get("effort") if responses else body.get("reasoning_effort")
        if effort and not can.get("thinks"):
            raise self.no(400, "", "`reasoning_effort` is not supported with this model", "reasoning_effort")

    def broken(self, said):
        yield "event: error\n" + self.line(self.error(500, "", said))


class Mistral(Kind):
    """opencode (packages/ai: protocols/openai-chat.ts and mistral-chat.ts), pi-mono (api/mistral-conversations.ts), langchain_mistralai and vercel/ai (packages/mistral, with streams):
    ids of calls have nine letters or digits, no message of yours comes right after a result, fields that it doesn't know are a 422, and thoughts are parts of the content."""
    base, key, whole, index, usage = "/mistral/v1", True, True, "none", "last"
    models = {"mistral-medium-latest": {"room": 131072, "sees": True, "thinks": True}, "codestral-latest": {"room": 131072}}
    takes = {"model", "messages", "stream", "tools", "tool_choice", "reasoning_effort", "temperature", "max_tokens", "top_p", "stop", "random_seed", "response_format", "parallel_tool_calls", "prompt_mode", "safe_prompt", "n", "metadata", "prompt_cache_key"}

    def listed(self, name, can):
        return {"id": name, "object": "model", "created": 1780000000, "owned_by": "mistralai", "name": name, "description": "", "max_context_length": self.fake.room or can["room"], "aliases": [],
                "capabilities": {"completion_chat": True, "function_calling": True, "vision": bool(can.get("sees"))}, "type": "base"}

    def error(self, status, kind, said, param=None):
        return {"object": "error", "message": said, "type": {429: "rate_limited"}.get(status, kind or "invalid_request_error"), "param": param, "code": {429: "1300"}.get(status, "3000")}

    def unknown(self, method, path):
        return No(404, {"message": "no Route matched with those values", "request_id": secrets.token_hex(16)})

    def keyless(self):
        return No(401, {"detail": "Unauthorized"})

    def full(self, n, room):
        return self.no(400, "invalid_request_prompt", "Prompt contains %d tokens and 0 draft tokens, too large for model with %d maximum context length" % (n, room))

    def blind(self, model):  # these words aren't confirmed
        return No(400, {"object": "error", "message": "Image input is not enabled for this model", "type": "invalid_request_invalid_args", "param": None, "code": "3051"})

    def broken(self, said):
        yield self.line({"error": {"message": said, "code": 500}})

    def check(self, body, can, responses):
        extra = [{"type": "extra_forbidden", "loc": ["body", k], "msg": "Extra inputs are not permitted", "input": v} for k, v in body.items() if k not in self.takes]
        if extra:
            raise No(422, {"object": "error", "message": {"detail": extra}, "type": "invalid_request_error", "param": None, "code": None})
        before = None
        for m in body["messages"]:
            if m["role"] == "user" and before == "tool":
                raise self.no(400, "invalid_request_message_order", "Unexpected role 'user' after role 'tool'")
            for i in [c["id"] for c in m.get("tool_calls") or ()] + ([m["tool_call_id"]] if m["role"] == "tool" else []):
                if not re.fullmatch(r"[a-zA-Z0-9]{9}", i):
                    raise self.no(400, "invalid_function_call", "Tool call id was %s but must be a-z, A-Z, 0-9, with a length of 9." % i)
            before = m["role"]
        if before not in ("user", "tool"):
            raise self.no(400, "invalid_request_message_order", "Expected last role User or Tool (or Assistant with prefix True) for serving but got %s" % before)

    def new_id(self):
        return secrets.token_hex(5)[:9]

    def thinking(self, text):
        return [{"content": [{"type": "thinking", "thinking": [{"type": "text", "text": p}]}]} for p in pieces(text, 9)]

    def texts(self, text, thought):
        return [{"content": [{"type": "text", "text": p}] if thought else p} for p in pieces(text, 9)]


class DeepSeek(Kind):
    """vercel/ai (packages/deepseek: chat and responses, with recorded streams) and https://api-docs.deepseek.com. In Chat Completions, a turn with calls
    needs its reasoning_content back, also a turn that another model wrote."""
    base, key, usage, filters = "/deepseek/v1", True, "last", True
    comments = (": keep-alive\n\n",)
    responses = {"thoughts": "text"}
    models = {"deepseek-flash": {"room": 1000000, "sees": True, "thinks": True}, "deepseek-v4-pro": {"room": 1000000, "thinks": True}}

    def listed(self, name, can):
        return {"id": name, "object": "model", "owned_by": "deepseek", "context_window": can["room"], "effort": {"supported_levels": ["low", "high", "max"], "default_level": "high"}}

    def error(self, status, kind, said, param=None):
        return {"error": {"message": said, "type": {401: "authentication_error", 402: "unknown_error", 429: "rate_limit_error"}.get(status, "invalid_request_error" if status < 500 else "server_error"), "param": None, "code": "invalid_request_error"}}

    def unknown(self, method, path):
        return No(404, None, "")

    def full(self, n, room):
        return self.no(400, "", "This model's maximum context length is %d tokens. However, you requested %d tokens (%d in the messages, 0 in the completion). Please reduce the length of the messages or completion." % (room, n, n))

    def blind(self, model):
        return self.no(400, "", "Invalid content type. image_url is not supported for this model.")

    def chat(self, blocks, body):
        """It always thinks, unless it's told not to."""
        if "none" in (body.get("reasoning_effort"), (body.get("reasoning") or {}).get("effort")):
            return super().chat([b for b in blocks if b[0] != "think"], body)
        return super().chat(blocks if any(b[0] == "think" for b in blocks) else [("think", "Hm.")] + blocks, body)

    def respond(self, blocks, body):
        return super().respond([b for b in blocks if b[0] != "think"] if (body.get("reasoning") or {}).get("effort") == "none" else blocks, body)

    def check(self, body, can, responses):
        if not responses and any(m["role"] == "assistant" and m.get("tool_calls") and "reasoning_content" not in m for m in body["messages"]):
            raise self.no(400, "", "The `reasoning_content` in the thinking mode must be passed back to the API.")

    def tokens(self, body, blocks):
        usage = super().tokens(body, blocks)
        hit = usage["prompt_tokens_details"]["cached_tokens"]
        return dict(usage, prompt_cache_hit_tokens=hit, prompt_cache_miss_tokens=usage["prompt_tokens"] - hit)


class OldDeepSeek(DeepSeek):
    """The same without Responses, for what only Chat Completions does."""
    base, responses = "/deepseek-chat/v1", None


class Together(Kind):
    """https://docs.together.ai/reference/models.md (the list of models is a plain array) and pi-mono (utils/overflow.ts)."""
    base, key, thought = "/together/v1", True, "reasoning"
    models = {"Qwen/Qwen3.5-397B-A17B": {"room": 262144, "sees": True, "thinks": True}, "meta-llama/Llama-3.3-70B-Instruct-Turbo": {"room": 131072}}

    def listed(self, name, can):
        return {"id": name, "object": "model", "created": 1780000000, "type": "chat", "running": False, "display_name": name.split("/")[1], "organization": name.split("/")[0], "context_length": self.fake.room or can["room"], "pricing": {"input": 0.6, "output": 3.6}}

    def list(self):
        return super().list()["data"]

    def error(self, status, kind, said, param=None):
        return {"id": secrets.token_hex(8), "error": {"message": said, "type": kind or "invalid_request_error", "param": param, "code": {429: "rate_limit", 401: "invalid_api_key"}.get(status)}}

    def full(self, n, room):
        return self.no(400, "", "The input (%d tokens) is longer than the model's context length (%d tokens)." % (n, room))


class Gemini(Kind):
    """opencode (openai-chat.ts), litellm and https://ai.google.dev/gemini-api/docs/openai: errors stand in an array, ids of models begin with models/, thoughts aren't
    shown, calls come whole with a signature in extra_content, and the first call of each step of the current turn needs its signature back. A reply with
    calls ends with "stop" (discuss.ai.google.dev, tag openai-compatibility)."""
    base, key, whole, usage, hello, stops, filters = "/gemini/v1beta/openai", True, True, "last", None, True, True
    models = {"models/gemini-3-pro": {"room": 1048576, "sees": True}, "models/gemini-3-flash": {"room": 1048576, "sees": True}}

    def listed(self, name, can):
        return {"id": name, "object": "model", "owned_by": "google", "display_name": name.split("/")[1].replace("-", " ").title()}

    def error(self, status, kind, said, param=None):
        return [{"error": {"code": status, "message": said, "status": {400: "INVALID_ARGUMENT", 404: "NOT_FOUND", 429: "RESOURCE_EXHAUSTED", 503: "UNAVAILABLE"}.get(status, "INTERNAL")}}]

    def unknown(self, method, path):
        return No(404, None, HTML % ("Error 404 (Not Found)!!1", "404. That's an error."))

    def keyless(self):
        return self.no(400, "", "API key not valid. Please pass a valid API key.")

    def full(self, n, room):
        return self.no(400, "", "The input token count (%d) exceeds the maximum number of tokens allowed (%d)." % (n, room))

    def check(self, body, can, responses):
        if body.get("reasoning_effort") not in (None, "none", "minimal", "low", "medium", "high"):
            raise self.no(400, "", "Invalid reasoning_effort: %s" % body["reasoning_effort"])
        now = max((n for n, m in enumerate(body["messages"]) if m["role"] == "user" and "[From the tool call above:]" not in json.dumps(m["content"])), default=0)
        for m in body["messages"][now:]:
            if m.get("tool_calls") and not ((m["tool_calls"][0].get("extra_content") or {}).get("google") or {}).get("thought_signature"):
                raise self.no(400, "", "Function call is missing a thought_signature in functionCall parts. This is required for tools to work correctly, and missing thought_signature may lead to degraded model performance.")

    def broken(self, said):  # whether it's an array here as well isn't known
        yield self.line(self.error(500, "", said)[0])

    def calls(self, n, name, arguments):
        call = {"index": n, "id": "function-call-" + str(secrets.randbelow(10 ** 18)), "type": "function", "function": {"name": name, "arguments": arguments}}
        return [{"role": "assistant", "tool_calls": [dict(call, extra_content={"google": {"thought_signature": secrets.token_urlsafe(90)}}) if not n else call]}]


class Cloudflare(Kind):
    """A service behind Cloudflare that has no Responses, and answers a request for it with a web page that forbids it."""
    base = "/cloudflare/v1"
    models = {"@cf/zai-org/glm-5.2": {"room": 262144, "thinks": True}, "@cf/moonshotai/kimi-k2.7": {"room": 262144, "sees": True, "thinks": True}}

    def unknown(self, method, path):
        return No(403, None, HTML % ("Attention Required! | Cloudflare", "Sorry, you have been blocked")) if path.endswith("/responses") else super().unknown(method, path)


KINDS = {k.base.split("/")[1]: k for k in (Ollama, LMStudio, OldLMStudio, LlamaCpp, VLLM, LiteLLM, OpenRouter, Groq, Mistral, DeepSeek, OldDeepSeek, Together, Gemini, Cloudflare)}


class Handler(Talk):
    def do_GET(self):
        self.go("GET", None)

    def do_POST(self):
        self.go("POST", json.loads(self.body() or b"{}"))

    def go(self, method, body):
        fake, path = self.fake, urllib.parse.urlsplit(self.path).path
        kind = fake.kinds.get(path.split("/")[1])
        if path == "/stand-in":
            return self.set()
        if not kind:
            return self.page("Services like OpenAI", "<ul>" + "".join("<li>%s: <code>%s</code>" % (k, fake.at(k)) for k in fake.kinds) + "</ul>")
        if body:
            fake.requests.append({"kind": kind.base.split("/")[1], "path": path, "body": body})
        try:
            if not path.startswith(kind.base + "/"):
                raise kind.unknown(method, path)
            got = kind.answer(method, path[len(kind.base):], self.who(), body)
            if not isinstance(got, tuple):
                return self.json(200, got)
            error = self.first(got[0])
            if error:
                raise kind.refusal(*error[1:], body["model"])
            self.tell(got[1])
        except No as e:
            if body:
                fake.no.append((kind.base.split("/")[1], e.status, e.body or e.raw))
            if e.raw is not None:
                return self.raw(e.status, e.raw.encode(), "text/html; charset=utf-8" if "<" in e.raw else "text/plain", **e.headers)
            self.json(e.status, e.body, **e.headers)


class FakeCompatible(Stand):
    knobs = {"room": int, "pace": float, "trouble": str}

    def __init__(self, port=0):
        self.requests, self.no, self.room, self.trouble = [], [], 0, ""
        self.kinds = {name: kind(self) for name, kind in KINDS.items()}
        self.listen(port, Handler)
        self.switches = {"service down": self.turn(trouble="down"), "slow": self.turn(pace=0.3), "too many requests": self.turn(trouble="busy"), "chats are too long": self.turn(room=11000)}

    def at(self, name):
        return self.url + self.kinds[name].base
