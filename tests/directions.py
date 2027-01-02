"""Steers the stand-ins from inside a chat: a message says what the stand-in answers. So one Qubane can be tried by hand, or by a
program that uses the page, with any service, and also what rarely happens can be made to happen.

    Hello                          a short answer that repeats the start of the message
    !think Let me see.             lines that start with ! are what it answers, in this order
    !text I'll look.               \\n is a new line
    !tool shell {"command": "ls"}  a tool call
    !update I found it.            a message between two steps that comes as a summary in a thinking block, only from Claude
    !next                          the rest answers the next request of this turn, after the results of the tools
    !text Two files.

    !wait 5                        seconds without anything
    !long 3000                     a text with this many words
    !sample                        a text with every kind of formatting
    !cut                           the connection drops here
    !break Overloaded              an error in the middle of the reply, the way this service sends one
    !limit                         the reply ends because it got too long
    !refuse cyber                  the service stops the model here, and says of which kind that was
    !redacted                      reasoning that only the service itself can read
    !error 529 overloaded_error Overloaded         refuses with a status, a kind and a message
    !error 429 rate_limit_error Slow down after=5  with a Retry-After
    !error 500 api_error Oops times=2              only the first two times, so that trying again works

After the last !next it answers "Done." A subagent's task and a scheduled task can have directions too."""

import json
import re
import threading

SAMPLE = """# A heading

Some **bold**, *italic*, ~~struck~~ and `code` with a [link](https://example.com/a?b=1&c=2) and $e^{i\\pi} = -1$.

- one
  - inside
- [x] done

1. first
2. second

> A quote

| Name | Number |
|:--|--:|
| a \\| b | 1 |
| ü 漢字 🙂 | 22 |

```python
def f(x):
    return "<b>not bold</b>"
```

$$\\int_0^1 x^2\\,dx = \\tfrac{1}{3}$$

<script>alert(1)</script>
"""

times, lock = {}, threading.Lock()


def sections(text):
    """The replies that a message asks for, as blocks like those of fake_claude's scripts. None when it has no directions."""
    if not re.search(r"^!\w", text, re.M):
        return None
    out = [[]]
    for line in text.split("\n"):
        found = re.match(r"!(\w+) ?(.*)", line.strip())
        if not found:
            continue
        word, rest = found.groups()
        if word == "next":
            out.append([])
        elif word in ("think", "text", "update"):
            out[-1].append((word, rest.replace("\\n", "\n")))
        elif word == "tool":
            name, _, raw = rest.partition(" ")
            out[-1].append(("tool", name, json.loads(raw or "{}")))
        elif word == "long":
            out[-1].append(("text", " ".join("word%d" % n + (".\n\n" if n % 60 == 59 else "") for n in range(int(rest or 1000)))))
        elif word == "sample":
            out[-1].append(("text", SAMPLE))
        elif word == "wait":
            out[-1].append(("wait", float(rest or 1)))
        elif word in ("cut", "limit"):
            out[-1].append((word,))
        elif word in ("refuse", "redacted"):
            out[-1].append((word, rest))
        elif word == "break":
            out[-1].append(("break", rest or "Overloaded"))
        elif word == "error":
            options = dict(re.findall(r" (after|times)=(\d+)", rest))
            status, kind, *said = re.sub(r" (after|times)=\d+", "", rest).split(" ", 2) + ["x"] * (rest.count(" ") < 1)
            out[-1].append(("error", int(status), kind, said[0] if said else kind, options))
        else:
            out[-1].append(("text", "There is no direction !%s." % word))
    return out


def reply(turns):
    """The answer to a request. turns: its messages in order, as ("user", text), ("assistant", "") or ("result", text)."""
    at = max((n for n, (who, text) in enumerate(turns) if who == "user" and (sections(text) or not re.match(r"\s*<|\s*\[", text))), default=None)
    if at is None:
        return [("text", "Done.")]
    text = turns[at][1]
    asked = sections(text)
    done = sum(who == "assistant" for who, _ in turns[at + 1:])
    if asked is None:
        return [("text", "You said: " + " ".join(text.split())[:80])] if not done else [("text", "Done.")]
    if done >= len(asked):
        return [("text", "Done.")]
    blocks = asked[done]
    for n, b in enumerate(blocks):
        if b[0] == "error" and "times" in b[4]:
            with lock:
                key = (text, len(turns), done)
                times[key] = times.get(key, 0) + 1
                if times[key] > int(b[4]["times"]):
                    blocks = blocks[:n] + blocks[n + 1:]
                    break
    return blocks or [("text", "Done.")]
