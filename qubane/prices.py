"""What replies cost when you pay for each. List prices of 27 December 2026, in dollars for a million tokens:
https://platform.claude.com/docs/en/about-claude/pricing and https://developers.openai.com/api/docs/pricing"""

# input, cache write (the short one, the long one is below), cache read, output
PRICES = {
    "fable-5-2": (8, 10, .20, 40), "mythos-5-2": (8, 10, .20, 40), "fable-5-1": (10, 12.5, .25, 50), "mythos-5-1": (10, 12.5, .25, 50),
    "fable-5": (10, 12.5, 1, 50), "mythos-5": (10, 12.5, 1, 50),
    "opus-5-6": (4, 5, .20, 20), "opus-5-5": (4, 5, .20, 20), "opus-5": (5, 6.25, .50, 25), "opus-4-8": (5, 6.25, .50, 25), "opus-4-7": (5, 6.25, .50, 25),
    "opus-4-6": (5, 6.25, .50, 25), "opus-4-5": (5, 6.25, .50, 25), "opus-4": (15, 18.75, 1.50, 75),
    "sonnet-5-6": (2, 2.5, .10, 10), "sonnet-5-5": (2, 2.5, .10, 10), "sonnet-5": (2, 2.5, .20, 10), "sonnet-4": (3, 3.75, .30, 15),
    "haiku-5-5": (.10, .125, .01, .50), "haiku-4-5": (1, 1.25, .10, 5),
    "gpt-6-3-astra": (8, 10, .40, 40), "gpt-6-2-sol": (2, 2.5, .10, 10), "gpt-6-1-terra": (1, 1.25, .05, 5), "gpt-6-luna": (.10, .125, .01, .50),
}
LONG = {"haiku-5-5": (100000, (.50, .625, .05, 2.50)), "gpt-6-3-astra": (272000, (16, 20, .80, 60)), "gpt-6-2-sol": (272000, (4, 5, .20, 15)), "gpt-6-1-terra": (272000, (2, 2.5, .10, 7.5)), "gpt-6-luna": (272000, (.20, .25, .02, .75))}  # above this many tokens of input, other prices count
KINDS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")


def cost(model, usage):
    """The price of one reply, or None for a model that isn't in the list."""
    name = max((n for n in PRICES if ("-%s-" % n) in "-%s-" % model.lower().split("[")[0].replace(".", "-")), key=len, default=None)
    if not name:
        return None
    counts = [usage.get(k) if isinstance(usage.get(k), int) else 0 for k in KINDS]
    most, higher = LONG.get(name, (0, None))
    prices = higher if higher and sum(counts[:3]) > most else PRICES[name]
    written = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    lasting = max((v for v in (written.get("ephemeral_1h_input_tokens"), written.get("long")) if isinstance(v, int)), default=0)
    more = min(lasting, counts[1]) * (prices[0] * (2.5 if name.startswith("gpt") else 2) - prices[1])  # an hour at Anthropic, 12 at OpenAI
    return (sum(n * p for n, p in zip(counts, prices)) + more) / 1e6
