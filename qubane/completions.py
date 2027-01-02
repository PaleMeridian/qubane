"""OpenAI's older API, Chat Completions. Many servers have only this one, above all those for models on your own PC."""

import json
import secrets

from .llm import ModelError, events

STOPS = {"length": "max_tokens", "content_filter": "refusal", "tool_calls": "tool_use", "function_call": "tool_use"}
THOUGHTS = ("reasoning_content", "reasoning")  # what servers call the reasoning
DONE = "Done."  # stands between results and what you wrote after them, for services that want a reply there


def turns(messages, system, thoughts=False, ids=str, between=False):
    """A conversation as this API has it. Results can only be text, so their pictures come after them, as if you had sent them.
    thoughts: DeepSeek refuses a chat in which a reply has no reasoning, such as one of another model. A space is enough for it.
    ids: makes the id of a call fit. between: does it want a reply between results and a message, as Mistral does?"""
    out = [{"role": "system", "content": system}] if system else []
    for m in messages:
        if m["role"] == "assistant":
            text, calls, kept = "\n\n".join(b["text"] for b in m["content"] if b["type"] == "text"), [], {}
            for b in m["content"]:
                if b["type"] == "kept":
                    kept.update(b["block"], calls={**kept.get("calls", {}), **b["block"].get("calls", {})})
            for b in m["content"]:
                if b["type"] == "tool_use":
                    calls.append(dict({"id": ids(b["id"]), "type": "function", "function": {"name": b["name"], "arguments": json.dumps(b["input"], ensure_ascii=False)}}, **kept.get("calls", {}).get(b["id"], {})))
            out.append(dict({"role": "assistant", "content": text or (None if calls else "")}, **{k: kept[k] for k in THOUGHTS if k in kept} or ({"reasoning_content": " "} if thoughts else {}), **({"tool_calls": calls} if calls else {})))
            continue
        parts = []
        for b in m["content"]:
            if b["type"] == "tool_result":
                content = [{"type": "text", "text": b["content"]}] if isinstance(b["content"], str) else b["content"]
                seen = [part(c) for c in content if c["type"] == "image"]
                out.append({"role": "tool", "tool_call_id": ids(b["tool_use_id"]), "content": "\n".join([c["text"] for c in content if c["type"] == "text"] + ["[The picture follows.]"] * bool(seen))})
                parts += [{"type": "text", "text": "[From the tool call above:]"}] * bool(seen) + seen
            else:
                parts.append(part(b))
        if parts and between and out and out[-1]["role"] == "tool":
            out.append({"role": "assistant", "content": DONE})
        if parts:  # only text goes as plain text, because some servers take nothing else
            out.append({"role": "user", "content": parts if any(p["type"] != "text" for p in parts) else "\n\n".join(p["text"] for p in parts)})
    return out


def part(b):
    return {"type": "text", "text": b["text"]} if b["type"] == "text" else {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (b["source"]["media_type"], b["source"]["data"])}}


def parts(content):
    """The texts in the content of a reply. Mistral sends a list when a model thinks, with its thoughts in it: those come as ("thinking", text)."""
    if isinstance(content, str):
        return [content] if content else []
    out = []
    for p in [p for p in content if isinstance(p, dict)] if isinstance(content, list) else ():
        text = p.get("thinking") if p.get("type") == "thinking" else p.get("text")
        text = "".join(t.get("text") or "" for t in text) if isinstance(text, list) else text
        if text:
            out.append(("thinking", text) if p.get("type") == "thinking" else text)
    return out


def told(response, wrong):
    """The reply, in the events that Anthropic's API has. wrong(error): makes an error of what a server says about one."""
    n, kind, field, stop, usage, calls, extra, held, inside = -1, None, None, None, {}, {}, {}, "", False
    thought, where, tools = "", {}, []

    def end():
        nonlocal kind
        if kind:
            more = {"kept": {field: thought}} if kind == "thinking" and field else {}
            yield dict({"type": "content_block_stop", "index": n}, **more)
        kind = None

    def write(what, text):
        nonlocal n, kind
        if kind != what:
            if not text.strip():
                return
            yield from end()
            n, kind, text = n + 1, what, text.lstrip("\n")
            yield {"type": "content_block_start", "index": n, "content_block": {"type": what, what: ""}}
        yield {"type": "content_block_delta", "index": n, "delta": {"type": what + "_delta", what: text}}

    def split(text, last=False):
        """Some servers leave the reasoning in the text, between <think> and </think>. A tag can come in pieces."""
        nonlocal held, inside
        held += text
        while held:
            tag = "</think>" if inside else "<think>"
            if not inside and (n > -1 or not "<think>".startswith(held.lstrip()[:7]) and not held.lstrip().startswith("<think>")):  # it's only at the very beginning
                yield "text", held
                held = ""
            elif tag in held:
                before, held = held.split(tag, 1)
                if inside and before:
                    yield "thinking", before
                inside = not inside
                held = held.lstrip("\n")
                if not inside:
                    if held:
                        yield "text", held
                    held = ""
            elif last or inside and len(held) > 7:
                keep = 0 if last else 7
                yield ("thinking" if inside else "text"), held[:len(held) - keep]
                held = held[len(held) - keep:]
                return
            else:
                return
    for event in events(response):
        if event.get("error"):
            raise wrong(event["error"] if isinstance(event["error"], dict) else {"message": str(event["error"])})
        usage = event.get("usage") or usage
        for choice in (event.get("choices") or ())[:1]:
            delta = choice.get("delta") or choice.get("message") or {}
            for name in THOUGHTS:
                if isinstance(delta.get(name), str) and delta[name]:
                    field = field or name
                    if name == field:
                        thought += delta[name]
                        yield from write("thinking", delta[name])
            for p in parts(delta.get("content")):
                if isinstance(p, tuple):
                    yield from write(*p)
                    continue
                for what, text in split(p) if kind != "text" else [("text", p)]:
                    yield from write(what, text)
            for c in delta.get("tool_calls") or ():
                at, function = len(calls) if c.get("index") is None else c["index"], c.get("function") or {}
                if at not in calls or function.get("name") and c.get("id") and c["id"] != calls[at]:  # some give every call the same number
                    for what, text in split("", last=True):
                        yield from write(what, text)
                    yield from end()
                    n, calls[at] = n + 1, c.get("id")
                    where[at] = n
                    tools.append(n)
                    name = secrets.token_hex(5)[:9]  # an id of our own: some servers give none, or the same ones again in each reply
                    if c.get("extra_content"):
                        extra[n] = {name: {"extra_content": c["extra_content"]}}
                    yield {"type": "content_block_start", "index": n, "content_block": {"type": "tool_use", "id": name, "name": function.get("name") or "", "input": {}}}
                given = function.get("arguments")
                if given:
                    yield {"type": "content_block_delta", "index": where[at], "delta": {"type": "input_json_delta", "partial_json": given if isinstance(given, str) else json.dumps(given)}}
            stop = choice.get("finish_reason") or stop
    if not stop:
        raise ModelError("connection", "The connection ended in the middle of a reply.")
    for what, text in split("", last=True):
        yield from write(what, text)
    yield from end()
    for t in tools:  # only now, because their arguments may come in turns
        yield dict({"type": "content_block_stop", "index": t}, **({"kept": {"calls": extra[t]}} if t in extra else {}))
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or usage.get("prompt_cache_hit_tokens") or 0
    yield {"type": "message_delta", "delta": {"stop_reason": "tool_use" if calls and stop != "length" else STOPS.get(stop, "end_turn")},
           "usage": {"input_tokens": max(0, (usage.get("prompt_tokens") or 0) - cached), "cache_read_input_tokens": cached, "cache_creation_input_tokens": 0, "output_tokens": usage.get("completion_tokens") or 0}}
    yield {"type": "message_stop"}
