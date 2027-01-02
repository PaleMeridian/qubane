"""What Anthropic's API refuses, and how it counts, for fake_claude.py when it's strict.

Where it's from: the SDK (anthropics/anthropic-sdk-python, src/anthropic/types: which fields there are) and the documentation at
platform.claude.com/docs/en: api/errors, build-with-claude/thinking-troubleshooting, .../preserved-thinking/prefix-checks, .../effort,
.../prompt-caching, models/opus-5-6/migration-guide. The words of those marked with (seen) aren't in there: they are
as people reported them over the years, so the real ones may have changed since."""

import base64
import hashlib
import json
import re

ALL = ("low", "medium", "high", "xhigh", "max")
IMAGES = {"image/png": b"\x89PNG", "image/jpeg": b"\xff\xd8\xff", "image/gif": b"GIF8", "image/webp": b"RIFF"}


def model(name, title, efforts=ALL, thinking=("adaptive",), bound=True, holds=1000000, most=128000, least=512):
    """bound: its reasoning only counts behind exactly what was in front of it when it was written."""
    yes = lambda on: {"supported": bool(on)}
    return {"type": "model", "id": name, "display_name": title, "created_at": "2026-10-01T00:00:00Z", "lifecycle": "active", "line": name.split("-")[1], "max_input_tokens": holds, "max_tokens": most,
            "capabilities": {"batch": yes(1), "citations": yes(1), "image_input": yes(1), "pdf_input": yes(1), "structured_outputs": yes(1),
                             "effort": dict({e: yes(e in efforts) for e in ALL}, **yes(efforts)),
                             "thinking": dict(yes(thinking), types={t: yes(t in thinking) for t in ("adaptive", "enabled", "disabled", "between_tools")})}}, bound, least


KNOWN = {m[0]["id"]: m for m in (
    model("claude-opus-5-6", "Claude Opus 5.6"), model("claude-sonnet-5-6", "Claude Sonnet 5.6"),
    model("claude-haiku-5-5", "Claude Haiku 5.5", thinking=("adaptive", "disabled")),
    # older ones that want a number of tokens to think with, and know no effort
    model("claude-haiku-4-5-20251001", "Claude Haiku 4.5", efforts=(), thinking=("enabled", "disabled"), bound=False, holds=200000, most=64000, least=4096))}

TOP = {"model", "messages", "max_tokens", "cache_control", "container", "diagnostics", "inference_geo", "metadata", "output_config", "service_tier", "speed", "stop_sequences", "stream",
       "system", "temperature", "thinking", "tool_choice", "tools", "top_k", "top_p"}
FIELDS = {"text": {"text", "citations", "cache_control"}, "image": {"source", "cache_control"}, "document": {"source", "title", "context", "citations", "cache_control"},
          "tool_use": {"id", "name", "input", "caller", "cache_control"}, "tool_result": {"tool_use_id", "content", "is_error", "status", "cache_control"},
          "thinking": {"thinking", "signature"}, "redacted_thinking": {"data"}}
TOOL = {"name", "description", "input_schema", "cache_control", "type", "strict", "defer_loading", "allowed_callers", "input_examples", "eager_input_streaming"}
EXTRA = "%s: Extra inputs are not permitted"


class Refused(Exception):
    def __init__(self, message, status=400, kind="invalid_request_error"):
        super().__init__(message)
        self.status, self.kind = status, kind


def blocks(content):
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


def tokens(value):
    """About as many as it would be: four letters each, and 1500 for a picture."""
    if isinstance(value, dict) and value.get("type") == "image":
        return 1500
    if isinstance(value, dict):
        return sum(len(k) // 4 + tokens(v) for k, v in value.items() if k != "cache_control")
    return sum(map(tokens, value)) if isinstance(value, list) else len(str(value)) // 4 + 1


# ---------------------------------------------------------------- reasoning, and what it's bound to

def before(body, at=None, inner=0):
    """A fingerprint of everything in front of a block: the system prompt, the tools and the messages, without marks for the cache.
    Behind the dot: the reasoning just before it."""
    plain = lambda b: {k: v for k, v in b.items() if k != "cache_control"}
    parts, last = [[plain(b) for b in blocks(body.get("system") or [])], [plain(t) for t in body.get("tools") or []]], ""
    for n, m in enumerate(body["messages"][:at if at is None else at + 1]):
        inside = blocks(m["content"])[:inner] if n == at else blocks(m["content"])
        for b in inside:
            last = b.get("signature") or b.get("data") or last if "thinking" in b["type"] else last
        rest = [dict(plain(b), content=[plain(c) for c in blocks(b.get("content") or [])]) if b["type"] == "tool_result" else plain(b) for b in inside if "thinking" not in b["type"]]
        if rest and parts[-1] and isinstance(parts[-1], tuple) and parts[-1][0] == m["role"]:
            parts[-1][1].extend(rest)
        elif rest:
            parts.append((m["role"], rest))
    return ".".join(hashlib.sha256(t.encode()).hexdigest()[:24] for t in (json.dumps(parts, sort_keys=True), last))


def envelope(kind, rest=b""):
    """The outside of a real signature, with the kind of the block."""
    for number in (8, 1, 2):
        kind = bytes((number << 3 | 2, len(kind))) + kind
    return base64.b64encode(kind + rest).decode()


def sign(name, there, text="", kind=b"thinking"):
    """The stand-in's signature. It says itself what it's for, so it also holds after a restart."""
    return envelope(kind, ("stand-in|%s|%s|%s|" % (name, there, hashlib.sha256(text.encode()).hexdigest()[:24])).encode() + b"x" * 60)


def signed(text):
    try:
        found = base64.b64decode(text, validate=True).decode().split("|")
        return found[1:4] if found[0].endswith("stand-in") and len(found) == 5 else None
    except ValueError:
        return None


def check_thinking(body, bound):
    first = True  # the oldest may be left out, but none from the middle
    for n, m in enumerate(body["messages"]):
        for i, b in enumerate(blocks(m["content"])):
            if "thinking" not in b.get("type", ""):
                continue
            at = "messages.%d.content.%d" % (n, i)
            if m["role"] != "assistant":
                raise Refused("messages.%d.content: thinking blocks may only be in `assistant` messages" % n)
            field = "signature" if b["type"] == "thinking" else "data"
            if field not in b:
                raise Refused("%s.%s.%s: Field required" % (at, b["type"], field))
            found = signed(b[field])
            if not found:
                raise Refused("%s: Invalid `%s` in `%s` block" % (at, field, b["type"]))
            if found[2] != hashlib.sha256(b.get("thinking", "").encode()).hexdigest()[:24]:
                raise Refused(at + ": `thinking` or `redacted_thinking` blocks in the latest assistant message cannot be modified. These blocks must remain as they were in the original response.")
            there, was = before(body, n, i), found[1]
            wrong = there.partition(".")[0] != was.partition(".")[0] or not first and there != was
            first = False
            if bound and KNOWN.get(found[0], (0, False))[1] and wrong:
                raise Refused(at + ": Invalid `signature` in `thinking` block. The block is bound to a different conversation. Remove the block, or set `thinking.block_binding.prefix_mismatch_behavior` to "
                              '"drop_block". That setting requires the `thinking-binding-controls-2026-08-01` value in the `anthropic-beta` header.')


# ---------------------------------------------------------------- the rules

def check(body, headers, key):
    """Raises Refused with what the API would say."""
    if not headers.get("x-api-key"):
        raise Refused("x-api-key header is required", 401, "authentication_error")
    if headers["x-api-key"] != key:
        raise Refused("invalid x-api-key", 401, "authentication_error")
    if not headers.get("anthropic-version"):
        raise Refused("anthropic-version: header is required")
    if body is None:  # only the list of models
        return
    for name in body:
        if name not in TOP:
            raise Refused(EXTRA % name)
    for name in ("model", "messages", "max_tokens"):
        if name not in body:
            raise Refused(name + ": Field required")
    if body["model"] not in KNOWN:
        raise Refused("model: " + body["model"], 404, "not_found_error")
    info, bound, _ = KNOWN[body["model"]]
    if not body["messages"]:
        raise Refused("messages: at least one message is required")
    if not 0 < body["max_tokens"] <= info["max_tokens"]:
        raise Refused("max_tokens: %d > %d, which is the maximum allowed number of output tokens for %s" % (body["max_tokens"], info["max_tokens"], body["model"]))  # (seen)
    check_settings(body, info["capabilities"])
    check_tools(body, info["capabilities"])
    check_messages(body)
    check_marks(body)
    check_thinking(body, bound)
    if tokens(body) > info["max_input_tokens"]:
        raise Refused("prompt is too long: %d tokens > %d maximum" % (tokens(body), info["max_input_tokens"]))  # (seen)


def check_settings(body, can):
    thinking, effort = body.get("thinking") or {}, (body.get("output_config") or {}).get("effort")
    kind, types = thinking.get("type"), {t for t, v in can["thinking"]["types"].items() if v["supported"]}
    if thinking and kind not in types:
        raise Refused({"adaptive": "adaptive thinking is not supported on this model",
                       "enabled": '"thinking.type.enabled" is not supported for this model. Use "thinking.type.adaptive" and "output_config.effort" to control thinking behavior.',
                       "disabled": '"thinking.type.disabled" is not supported for this model. Use "thinking.type.adaptive" and to minimize thinking, set "output_config.effort" to "low".',
                       "between_tools": '"thinking.type.between_tools" is not supported for this model.'}.get(kind, "thinking: Input tag '%s' found using 'type' does not match any of the expected tags" % kind))
    for name in thinking:
        if name not in {"adaptive": ("type", "display"), "enabled": ("type", "display", "budget_tokens")}.get(kind, ("type",)):
            raise Refused(EXTRA % ("thinking.%s.%s" % (kind, name)))
    if thinking.get("display", "summarized") not in ("summarized", "omitted"):
        raise Refused("thinking.%s.display: Input should be 'summarized', 'omitted'" % kind)
    if kind == "enabled":
        if thinking.get("budget_tokens", 0) < 1024:
            raise Refused("thinking.enabled.budget_tokens: Input should be greater than or equal to 1024")  # (seen)
        if thinking["budget_tokens"] >= body["max_tokens"]:
            raise Refused("`max_tokens` must be greater than `thinking.budget_tokens`. Please consult our documentation at https://docs.claude.com/en/docs/build-with-claude/extended-thinking#max-tokens-and-context-window-size")  # (seen)
    if effort is not None and effort not in ALL:
        raise Refused("output_config.effort: Input should be 'low', 'medium', 'high', 'xhigh' or 'max'")
    if effort and not can["effort"]["supported"]:
        raise Refused("This model does not support the effort parameter.")  # (seen)
    if effort and not can["effort"][effort]["supported"]:
        raise Refused("This model does not support effort level '%s'." % effort)  # (seen)
    if kind == "disabled" and effort in ("xhigh", "max"):
        raise Refused("output_config.effort '%s' is not supported when thinking is disabled on this model. Use effort 'high' or below, or enable thinking." % effort)
    if (body.get("temperature", 1) != 1 or "top_k" in body or "top_p" in body) and "adaptive" in types:
        raise Refused("`temperature`, `top_p` and `top_k` are not supported for this model.")  # that it refuses them is known, the words aren't


def check_tools(body, can):
    names = [t.get("name") for t in body.get("tools") or []]
    for n, t in enumerate(body.get("tools") or []):
        for name in t:
            if name not in TOOL:
                raise Refused(EXTRA % ("tools.%d.custom.%s" % (n, name)))
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", t.get("name") or ""):
            raise Refused("tools.%d.custom.name: String should match pattern '^[a-zA-Z0-9_-]{1,128}$'" % n)  # (seen)
        if (t.get("input_schema") or {}).get("type") != "object":
            raise Refused("tools.%d.custom.input_schema.type: Field required" % n)  # (seen)
    if len(set(names)) < len(names):
        raise Refused("tools: Tool names must be unique.")  # (seen)
    choice = (body.get("tool_choice") or {}).get("type")
    if choice in ("any", "tool") and not can["thinking"]["types"]["disabled"]["supported"]:
        raise Refused('tool_choice: type "tool" and "any" are not supported for this model.')
    if choice in ("any", "tool") and (body.get("thinking") or {}).get("type") not in (None, "disabled"):
        raise Refused("Thinking may not be enabled when tool_choice forces tool use.")  # (seen)


def check_messages(body):
    messages, seen = body["messages"], set()
    if messages[0]["role"] != "user":
        raise Refused('messages: first message must use the "user" role')  # (seen)
    for n, m in enumerate(messages):
        if m.get("role") not in ("user", "assistant", "system"):
            raise Refused("messages.%d.role: Input should be 'user', 'assistant' or 'system'" % n)
        for name in m:
            if name not in ("role", "content"):
                raise Refused(EXTRA % ("messages.%d.%s" % (n, name)))
        if not m["content"]:
            raise Refused("messages.%d: all messages must have non-empty content except for the optional final assistant message" % n)  # (seen)
        inside = blocks(m["content"])
        for i, b in enumerate(inside):
            check_block(b, "messages.%d.content.%d" % (n, i))
        earlier = {b["id"] for b in blocks(messages[n - 1]["content"]) if b["type"] == "tool_use"} if n else set()
        for i, b in enumerate(inside):
            if b["type"] == "tool_result" and b["tool_use_id"] not in earlier:
                raise Refused("messages.%d.content.%d: unexpected `tool_use_id` found in `tool_result` blocks: %s. Each `tool_result` block must have a corresponding `tool_use` block in the previous message." % (n, i, b["tool_use_id"]))  # (seen)
        calls = [b["id"] for b in inside if b["type"] == "tool_use"]
        if len(set(calls)) < len(calls) or seen & set(calls):
            raise Refused("messages.%d.content: `tool_use` ids must be unique" % n)  # (seen)
        seen |= set(calls)
        given = set()
        for b in blocks(messages[n + 1]["content"]) if n + 1 < len(messages) else ():
            if b["type"] != "tool_result":  # the results come first
                break
            given.add(b["tool_use_id"])
        open_ones = [c for c in calls if c not in given]
        if open_ones:
            raise Refused("messages.%d: `tool_use` ids were found without `tool_result` blocks immediately after: %s. Each `tool_use` block must have a corresponding `tool_result` block in the next message." % (n, ", ".join(open_ones)))
    if messages[-1]["role"] == "assistant":
        if "thinking" in blocks(messages[-1]["content"])[-1]["type"]:
            raise Refused("messages.%d: The final block in an assistant message cannot be `thinking`." % (len(messages) - 1))
        raise Refused("This model does not support assistant message prefill. The conversation must end with a user message.")
    # only with a number of tokens to think with
    turn = max((n for n, m in enumerate(messages) if m["role"] == "assistant"), default=None)
    if (body.get("thinking") or {}).get("type") == "enabled" and turn is not None:
        inside = blocks(messages[turn]["content"])
        if any(b["type"] == "tool_use" for b in inside) and "thinking" not in inside[0]["type"]:
            raise Refused("messages.%d.content.0.type: Expected `thinking` or `redacted_thinking`, but found `%s`. When `thinking` is enabled, a final `assistant` message must start with a thinking block "
                          "(preceeding the lastmost set of `tool_use` and `tool_result` blocks)." % (turn, inside[0]["type"]))  # (seen)


def check_block(b, at):
    kind = b.get("type")
    if kind not in FIELDS:
        raise Refused("%s: Input tag '%s' found using 'type' does not match any of the expected tags" % (at, kind))
    for name in b:
        if name != "type" and name not in FIELDS[kind]:
            raise Refused(EXTRA % ("%s.%s.%s" % (at, kind, name)))
    if kind == "text" and not b["text"]:
        raise Refused("messages: text content blocks must be non-empty")  # (seen)
    if kind == "text" and not b["text"].strip():
        raise Refused("messages: text content blocks must contain non-whitespace text")  # (seen)
    if kind == "tool_use" and not re.fullmatch(r"[a-zA-Z0-9_-]+", b["id"]):
        raise Refused("%s.tool_use.id: String should match pattern '^[a-zA-Z0-9_-]+$'" % at)  # (seen)
    if kind == "tool_use" and not isinstance(b["input"], dict):
        raise Refused("%s.tool_use.input: Input should be a valid dictionary" % at)  # (seen)
    if kind == "tool_result":
        for i, c in enumerate(blocks(b.get("content") or [])):
            check_block(c, "%s.tool_result.content.%d" % (at, i))
            if c["type"] not in ("text", "image", "document"):
                raise Refused("%s.tool_result.content.%d: Input tag '%s' found using 'type' does not match any of the expected tags" % (at, i, c["type"]))
    if kind == "image" and b["source"].get("type") == "base64":
        said = b["source"].get("media_type")
        if said not in IMAGES:
            raise Refused("%s.image.source.base64.media_type: Input should be 'image/jpeg', 'image/png', 'image/gif' or 'image/webp'" % at)
        try:
            data = base64.b64decode(b["source"]["data"], validate=True)
        except ValueError:
            raise Refused("%s.image.source.base64.data: Invalid base64 data" % at)
        really = next((k for k, start in IMAGES.items() if data.startswith(start)), None)
        if not really:
            raise Refused("Could not process image")  # (seen)
        if really != said:
            raise Refused("%s.image.source.base64: The image was specified using the %s media type, but the image appears to be a %s image" % (at, said, really))  # (seen)


def marks(body):
    """Every place that is marked for the cache, in order: (where, how long, what stands up to there)."""
    out, sofar = [], hashlib.sha256()
    each = [("tools.%d" % n, t) for n, t in enumerate(body.get("tools") or [])] + [("system.%d" % n, b) for n, b in enumerate(blocks(body.get("system") or []))]
    each += [("messages.%d.content.%d" % (n, i), b) for n, m in enumerate(body["messages"]) for i, b in enumerate(blocks(m["content"]))]
    count, every = 0, []
    for at, b in each:
        count += tokens(b)
        sofar.update(json.dumps({k: v for k, v in b.items() if k != "cache_control"}, sort_keys=True).encode() + b"\n")
        every.append((sofar.hexdigest(), count))
        if b.get("cache_control"):
            out.append((at, b["cache_control"].get("ttl", "5m"), sofar.hexdigest(), count))
    return out, every


def check_marks(body):
    found, last = marks(body)[0], None
    if len(found) > 4:
        raise Refused("A maximum of 4 blocks with cache_control may be provided. Found %d." % len(found))  # (seen)
    for at, ttl, *_ in found:
        if ttl not in ("5m", "1h"):
            raise Refused("%s.cache_control.ephemeral.ttl: Input should be '5m' or '1h'" % at)
        if ttl == "1h" and last == "5m":
            raise Refused("%s.cache_control.ttl: a ttl='1h' cache_control block must not come after a ttl='5m' cache_control block. Note that blocks are processed in the following order: `tools`, `system`, `messages`." % at)  # (seen)
        last = ttl


class Cache:
    """Remembers what was marked, so that the numbers in the usage are those that the real one would give."""

    def __init__(self):
        self.kept = {}

    def use(self, body, now):
        found, every = marks(body)
        total, name = every[-1][1], body["model"]
        found = [f for f in found if f[3] >= KNOWN[name][2]]
        have = max((count for start, count in every if self.kept.get((name, start), 0) > now), default=0) if found else 0  # the real one only looks back 20 blocks from each mark
        written = max(0, found[-1][3] - have) if found else 0
        long = max(0, max((count for _, ttl, _, count in found if ttl == "1h"), default=0) - have)  # those come first
        for _, ttl, start, _ in found:
            self.kept[name, start] = max(self.kept.get((name, start), 0), now + (3600 if ttl == "1h" else 300))
        return {"input_tokens": total - have - written, "cache_creation_input_tokens": written, "cache_read_input_tokens": have,
                "cache_creation": {"ephemeral_5m_input_tokens": written - long, "ephemeral_1h_input_tokens": long}}
