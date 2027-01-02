"""A stand-in for xAI: the sign-in with a code, the lists of models, how much of the plan is used, and the Responses API of the Grok program.

    xai = FakeXai()           for tests: a code is approved as soon as it's asked for. xai.answers has what is said before that
    xai = FakeXai(port=9002)  for a Qubane that runs: the page at xai.url/device has Approve and Deny. page=True or False chooses that as well

    Grok.issuer = xai.url, Grok.resource = xai.url + "/v1"

Answers come from xai.script, or from the messages when that is empty (tests/directions.py). The kind in "!error" can be one of Anthropic's
names or a code of xAI's, such as "!error 403 permission_denied You are not allowed".

What can't be said in a chat is set here, or while it runs at xai.url/stand-in?plan=used-up&life=60 (which also shows how it's set):

    life      seconds that access lasts (3600)
    plan      covered, used-up, or not-covered, where signing in works but nothing else does
    revoked   1 ends the sign-in from xAI's side
    expired   1 makes the codes that wait for you too old
    most      characters of a conversation that it takes in
    pace      seconds between the pieces of a reply
    trouble   down or busy: every request is refused with that

"!refuse cyber" is refused with xAI's words about its guidelines, and "!redacted" is reasoning without a summary. xai.switches has the troubles for a page with
buttons.

It's as strict as the real one: a refresh token works once, access that has ended is a 403, results of tools are only text, and "pattern" and
"format" in the rules of tools are refused. Where that was found: openclaw/openclaw (extensions/xai/xai-oauth.ts) for the sign-in, vercel/ai
(packages/xai/src/responses: xai-responses-api.ts and __fixtures__, which are recorded streams) for the rest."""

import html
import json
import secrets
import time
import urllib.parse

from tests import directions
from tests.fake_openai import Stand, Talk, events, length, part, turns, used

ENDED = {"code": "unauthenticated", "error": "The OAuth2 access token could not be validated. [WKE=unauthenticated:bad-credentials]"}
NOT_COVERED = {"code": "permission_denied", "error": "The caller does not have permission to execute the specified operation"}
USED_UP = {"code": "permission_denied", "error": "You have either run out of available resources or do not have an active Grok subscription. Manage subscriptions at https://grok.com"}
PLANS = {"used-up": (403, USED_UP), "not-covered": (403, NOT_COVERED)}
TROUBLE = {"down": (503, "unavailable", "Service temporarily unavailable. The model is at capacity and currently cannot serve this request. Please try again later."),
           "busy": (429, "resource_exhausted", "Too many requests. Please try again later.")}
OWN = {"rate_limit_error": (429, "resource_exhausted"), "overloaded_error": (503, "unavailable"), "api_error": (500, "internal"), "authentication_error": (403, "unauthenticated"), "not_found_error": (404, "not_found"), "invalid_request_error": (400, "invalid-argument")}


class XaiHandler(Talk):
    def no(self, status, code, said, **headers):
        self.json(status, {"code": code, "error": said}, **headers)

    def refused(self):
        fake, who = self.fake, self.who()
        fake.agents.add(self.headers.get("user-agent"))
        if not self.headers.get("x-grok-client-version") or self.headers.get("x-xai-token-auth") != "xai-grok-cli":
            self.no(426, "x", "Upgrade required")
        elif who not in fake.good or time.time() > fake.until.get(who, 1e12):
            self.json(403, ENDED)
        elif fake.trouble in TROUBLE:
            self.no(*TROUBLE[fake.trouble])
        elif fake.refuse or fake.plan in PLANS:
            self.json(*(fake.refuse or PLANS[fake.plan]))
        else:
            return False
        return True

    def do_GET(self):
        fake, path = self.fake, urllib.parse.urlsplit(self.path).path
        if path == "/stand-in":
            return self.set()
        if path == "/.well-known/openid-configuration":
            return self.json(200, {"issuer": fake.url, "device_authorization_endpoint": fake.url + "/oauth2/device/code", "token_endpoint": fake.url + "/oauth2/token", "revocation_endpoint": fake.url + "/oauth2/revoke"})
        if path == "/device":
            return self.device(self.asked())
        if self.refused():
            return
        if self.path == "/v1/billing?format=credits":
            return self.json(200, {"config": fake.billing, "subscription_tier": "X Premium"})
        if path != "/v1/models":
            return self.no(404, "not_found", "Not found")
        self.json(200, {"object": "list", "data": [dict(m, object="model", owned_by="xai", context_window=256000) for m in fake.models] + [{"id": "grok-imagine"}] if fake.models else []})

    def do_POST(self):
        fake, raw = self.fake, self.body().decode()
        if self.path == "/device":
            return self.device({k: v[0] for k, v in urllib.parse.parse_qs(raw).items()})
        if self.path.startswith("/oauth2/"):
            with fake.lock:
                return self.sign_in({k: v[0] for k, v in urllib.parse.parse_qs(raw).items()})
        if self.path != "/v1/responses":
            return self.no(404, "not_found", "Not found")
        body = json.loads(raw)
        assert self.headers["x-grok-model-override"] == body["model"]
        if self.refused():
            return
        for i in body["input"]:
            if i["type"] == "function_call_output" and not isinstance(i["output"], str):
                return self.no(400, "invalid-argument", "output must be a string")
        if '"pattern"' in json.dumps(body.get("tools", [])) or '"format"' in json.dumps(body.get("tools", [])):
            return self.no(400, "invalid-argument", "[invalid_client_tool_schema] unsupported regex pattern")
        blind = any(m["id"] == body["model"] and "image" not in m.get("input_modalities", ["image"]) for m in fake.models)
        if blind and '"input_image"' in json.dumps(body["input"]):
            return self.no(400, "invalid-argument", "Image inputs are not supported by this model.")
        if fake.most and len(json.dumps(body["input"])) > fake.most:
            return self.no(400, "invalid-argument", "This model's maximum prompt length is %d but the request contains %d tokens." % (fake.most // 4, len(json.dumps(body["input"])) // 4))
        usage = {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 600}, "output_tokens": 50, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 1050}
        with fake.lock:
            (fake.requests if body.get("tools") else fake.asked).append(body)
            blocks = [("text", "A fitting title" if "title" in (body.get("instructions") or "") else "ok")] if not body.get("tools") else fake.script.pop(0) if fake.script else None
        if blocks is None:
            blocks = [("error", 403, "permission_denied", "Content violates usage guidelines. Failed check: SAFETY_CHECK_TYPE_%s" % (b[1] or "OTHER").upper(), {}) if b[0] == "refuse" else b for b in directions.reply(turns(body["input"]))]
            error = self.first(blocks)
            if error:
                _, status, kind, said, options = error
                own, code = OWN.get(kind, (status, kind))
                return self.no(own if status == 529 or kind == "authentication_error" else status, code, said, **({"retry_after": options["after"]} if "after" in options else {}))
            usage = dict(used(body, blocks), num_sources_used=0, cost_in_usd_ticks=length(blocks))
        failed = next((b[1] for b in blocks if b[0] == "failed"), None)  # in a script: what the event says
        self.tell(events([("break", failed) if b[0] == "failed" else b for b in blocks], body, usage, self.broken, phases=False, call=lambda: "call_" + str(secrets.randbelow(10 ** 8)).zfill(8)))

    def broken(self, said, head, number):
        """vercel/ai (xai-responses-api.ts) knows both this event and response.failed. This one has its words right in it."""
        yield dict({"type": "error", "sequence_number": number()}, **(said if isinstance(said, dict) else {"code": None, "message": said}))

    # -- signing in

    def device(self, asked):
        fake, code = self.fake, asked.get("user_code", "").strip().upper()
        form = "<form method=post action=/device><p><label>Code <input name=user_code value='%s' placeholder='ABCD-1234' required></label><p>%s</form>"
        with fake.lock:
            waiting = next((d for d in fake.devices.values() if d["code"] == code and d["state"] == "authorization_pending"), None)
            if waiting and asked.get("choice"):
                waiting["state"] = "approved" if asked["choice"] == "approve" else "access_denied"
                return self.page("Approved" if asked["choice"] == "approve" else "Denied", "<p>You can close this page, and go back to the app.")
        if not waiting:
            return self.page("Enter the code", ("<p>This code isn't valid, or it is no longer." if code else "") + form % (html.escape(code, True), "<button>Continue</button>"))
        self.page("Sign in to Grok", "<p>An app would like to use your Grok account <b>me@example.com</b>. Is this the code that it shows?" + form % (html.escape(code, True), "<button name=choice value=approve>Approve</button><button name=choice value=deny>Deny</button>"))

    def sign_in(self, form):
        fake = self.fake
        fake.forms.append((self.path, form))
        if self.path == "/oauth2/revoke":
            if form.get("token") == "refresh%d" % fake.count:
                fake.good, fake.count = set(), fake.count + 1
            return self.json(200, {})
        if self.path == "/oauth2/device/code":
            code = secrets.token_hex(2).upper() + "-" + secrets.token_hex(2).upper() if fake.page else "ABCD-1234"
            device = secrets.token_hex(16)
            fake.devices[device] = {"code": code, "state": "authorization_pending" if fake.page else "approved", "end": time.time() + 1800, "asked": 0}
            return self.json(200, {"device_code": device, "user_code": code, "verification_uri": fake.url + "/device", "verification_uri_complete": fake.url + "/device?user_code=" + code, "expires_in": 1800, "interval": 1 if fake.page else 0.05})
        no = lambda error, said="": self.json(403 if error == "permission_denied" else 400, {"error": error, "error_description": said} if said else {"error": error})
        if form["grant_type"] == "refresh_token":
            if fake.revoked or form["refresh_token"] != "refresh%d" % fake.count:
                return no("invalid_grant", "Refresh token has been revoked or was used.")
        elif fake.answers:
            return no(fake.answers.pop(0))
        else:
            device = fake.devices.get(form["device_code"])
            if not device:
                return no("invalid_grant")
            early, device["asked"] = fake.page and time.time() - device["asked"] < 0.9, time.time()
            if fake.expired or time.time() > device["end"]:
                return no("expired_token")
            if device["state"] != "approved":
                return no("slow_down" if early and device["state"] == "authorization_pending" else device["state"])
            del fake.devices[form["device_code"]]  # each works once
        fake.count, fake.revoked, fake.expired, now = fake.count + 1, 0, 0, time.time()
        access = "h." + part({"exp": now + fake.life, "n": fake.count}) + ".x"
        fake.good, fake.until[access] = {access}, now + fake.life
        self.json(200, {"access_token": access, "refresh_token": "refresh%d" % fake.count, "id_token": "h." + part({"sub": "u1", "email": "me@example.com"}) + ".x", "token_type": "Bearer", "expires_in": 21600})


class FakeXai(Stand):
    knobs = {"life": int, "plan": str, "revoked": int, "expired": int, "most": int, "pace": float, "trouble": str}

    def __init__(self, port=0, page=None):
        self.page = bool(port) if page is None else page  # do you approve codes on the page?
        self.script, self.requests, self.asked, self.forms, self.agents = [], [], [], [], set()
        self.answers = []      # what the sign-in says before it works, such as "authorization_pending"
        self.refuse = None     # the answer to every request: (status, body)
        self.count, self.good, self.until, self.devices = 0, set(), {}, {}
        self.life, self.plan, self.revoked, self.expired, self.most, self.trouble = 3600, "covered", 0, 0, 0, ""
        self.models = [
            {"id": "grok-4.3", "input_modalities": ["text", "image"], "reasoning_efforts": ["none", "low", "high"]}, {"id": "grok-4.20-0309-reasoning", "input_modalities": ["text"]},
            {"id": "grok-4.7", "input_modalities": ["text", "image"], "api_backend": "responses", "reasoning_efforts": [{"value": "low"}, {"value": "medium"}, {"value": "high"}]}, {"id": "grok-4.20-multi-agent"}, {"id": "grok-build-0.1", "input_modalities": ["text", "image"]}]
        self.billing = {"creditUsagePercent": 12.5, "currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY", "end": "2027-01-03T10:00:00Z"}}
        self.listen(port, XaiHandler)
        self.switches = {"service down": self.turn(trouble="down"), "slow": self.turn(pace=0.3), "too many requests": self.turn(trouble="busy"), "sign-in expired": self.turn(revoked=1), "code too old": self.turn(expired=1),
                         "plan used up": self.turn(plan="used-up"), "plan not covered": self.turn(plan="not-covered"), "chats are too long": self.turn(most=30000)}

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        if name == "revoked" and value:
            self.good = set()
