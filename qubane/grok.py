"""Grok, with your Grok or X subscription. You approve a code on xAI's page, and Qubane gets its access from there.

This works the way it does in OpenClaw and Hermes, which xAI supports: the sign-in goes by the public ID of xAI's Grok program,
because apps can't register themselves, and requests go to the address that counts them toward the plan. xAI's ordinary API at
api.x.ai takes the same sign-in, but gives it nothing. Qubane still says that it's Qubane."""

import base64
import contextlib
import json
import re
import threading
import time

from .llm import EFFORTS, ModelError, moment, raw, read, seconds
from .openai import SignedIn

VERSION = "1.0.67"  # of the way of asking that this follows. Without one, or with one that is too old, xAI refuses with 426
CLIENT = "b1a00492-073a-47ea-816f-4c329264a828"
SCOPES = "openid profile email offline_access grok-cli:access api:access"
DEVICE = "urn:ietf:params:oauth:grant-type:device_code"
KEY = "An xAI API key works as well: add it as another service with the address https://api.x.ai/v1, which works like OpenAI. It's paid by use."
NOT_COVERED = "You're signed in, but xAI doesn't let this account's plan be used in other apps. It still works on grok.com. " + KEY
USED_UP = "xAI says that this account has no active Grok plan, or that nothing is left of it for now. You can see that at https://grok.com/dashboard. " + KEY


class Grok(SignedIn):
    id, name = "grok", "Grok"
    issuer, resource, token_path = "https://auth.x.ai", "https://cli-chat-proxy.grok.com/v1", "/oauth2/token"
    over = ("invalid_grant", "invalid_token")
    apart = True

    def __init__(self, settings):
        super().__init__(settings)
        self.signing = None  # while you sign in: {"step": "waiting" or "failed", "url", "code", "problem"}
        self.on_signed = lambda models, problem: None

    def identity(self):
        return self.have.get("sub"), self.have.get("email")

    # -- signing in

    def shown(self):
        return dict(self.signing) if self.signing else None

    def sign_in(self):
        """Ask for a code. Returns the address of the page on which you approve it, or None when that didn't work."""
        self.cancel()
        try:
            got = self._token({"client_id": CLIENT, "scope": SCOPES, "referrer": "qubane"}, "/oauth2/device/code")
            url, code, device = got.get("verification_uri_complete") or got["verification_uri"], str(got["user_code"]), got["device_code"]
            if not re.match(r"https://([\w-]+\.)*(x\.ai|grok\.com|x\.com)/", url) and not url.startswith(self.issuer + "/"):
                raise ModelError("refused", "its answer has an address that isn't xAI's")
        except (ModelError, KeyError, TypeError, ValueError) as e:
            self.signing = {"step": "failed", "problem": "xAI's sign-in couldn't be started: %s." % str(e).rstrip(".") if isinstance(e, ModelError) else "xAI's answer wasn't complete. Try it again."}
            return None
        now = self.signing = {"step": "waiting", "url": url, "code": code}
        threading.Thread(target=self._wait, args=(now, device, number(got.get("interval"), 5), time.monotonic() + number(got.get("expires_in"), 900)), daemon=True).start()
        return url

    def cancel(self):
        self.signing = None

    def _failed(self, now, problem):
        if self.signing is now:
            self.signing = {"step": "failed", "problem": problem}
            self.on_change()

    def _wait(self, now, device, pause, end):
        """Until you approved the code, or didn't."""
        while time.monotonic() < end:
            time.sleep(min(pause, 60))
            if self.signing is not now:
                return
            try:
                got = self._token({"grant_type": DEVICE, "client_id": CLIENT, "device_code": device})
            except ModelError as e:
                if e.kind == "slow_down":
                    pause += 5
                elif e.kind in ("access_denied", "authorization_denied"):
                    return self._failed(now, "You didn't allow it on xAI's page.")
                elif e.kind in ("expired_token", "invalid_grant"):
                    break
                elif e.kind == "permission_error":
                    return self._failed(now, NOT_COVERED)
                elif e.kind not in ("authorization_pending", "connection", "api_error", "refused"):  # the last ones say nothing about the code
                    return self._failed(now, "xAI didn't sign you in: %s." % str(e).rstrip("."))
                continue
            if self.signing is not now:
                return
            return self._signed_in(now, got)
        self._failed(now, "The code is no longer valid. Sign in again.")

    def _signed_in(self, now, got):
        if not got.get("access_token") or not got.get("refresh_token"):
            return self._failed(now, "xAI's answer wasn't complete. Try it again.")
        who = inside(got.get("id_token"))
        self._save(client_id=CLIENT, email=who.get("email") or who.get("name"), sub=who.get("sub"))
        self._keep(got)
        models, problem = [], ""
        try:  # xAI signs in everybody, but not every plan can be used here. A small question shows it
            models = self.models()
            if not models:
                raise ModelError("permission_error", NOT_COVERED)
            self.ask(models[0]["id"], "Answer with one word.", "Say ok.", timeout=60)
        except ModelError as e:
            problem = self.explain(e)
            if e.kind == "permission_error" and self.signing is now:
                self.sign_out()
                return self._failed(now, problem)
        if self.signing is not now:  # you cancelled it, or began again
            if self.have.get("access_token") == got["access_token"] or self.have.get("refresh_token") == got["refresh_token"]:
                self.sign_out()
                self.on_change()
            return
        self.signing = None
        self.on_signed(models, problem)

    def _token(self, form, path=""):
        try:
            return super()._token(form, path)
        except ModelError as e:
            if e.kind in ("permission_denied", "forbidden") or str(e) == "status 403":
                raise ModelError("permission_error", NOT_COVERED)
            raise

    def _keep(self, got):
        """An access token can end before the time that xAI names beside it."""
        life = number(got.get("expires_in"), 3600)
        ends = inside(got.get("access_token")).get("exp")
        if isinstance(ends, (int, float)) and ends > time.time():
            life = min(life, ends - time.time())
        super()._keep(dict(got, expires_in=max(life, 600)))  # it's renewed five minutes before. One that was refused is renewed at once

    # -- requests

    def headers(self, body):
        model = body.get("model") if isinstance(body, dict) else None
        return dict({"x-xai-token-auth": "xai-grok-cli", "x-grok-client-version": VERSION, "x-grok-client-mode": "headless"}, **({"x-grok-model-override": model} if model else {}))

    def _refused(self, response):
        """xAI answers a token that has ended with 403, like a plan that doesn't fit."""
        if response.status != 403:
            return super()._refused(response)
        said = raw(response)
        response.read = lambda *most: said
        return b"bad-credentials" in said or b"could not be validated" in said

    def _error(self, response):
        said = raw(response)
        with contextlib.suppress(ValueError, AttributeError):
            found = json.loads(said)
            if isinstance(found.get("error"), str):  # {"code": ..., "error": what is wrong}
                return self.wrong({"code": found.get("code"), "message": found["error"]}, response.status, seconds(response.headers))
        response.read = lambda *most: said
        return super()._error(response)

    def wrong(self, error, status=0, after=None):
        text, code = str(error.get("message") or ""), str(error.get("code") or "")
        if re.search(r"run out of (available resources|credits)|active grok subscription|need a grok subscription|used all available credits|spending.limit", text + " " + code, re.I):
            return ModelError("rate_limit_error", USED_UP, final=True)  # it starts again by itself, so persistent mode waits for it
        if status == 426:
            return ModelError("invalid_request_error", "xAI no longer accepts this version of Qubane. Update Qubane.")
        if "bad-credentials" in text + code or status == 401:
            return ModelError("authentication_error", self.again)
        if "usage guidelines" in text:  # a 403 as well, but about what was asked, not about the plan
            return ModelError("refusal", text)
        if (status == 403 or "permission" in code) and re.search(r"permission|not (allowed|authorized|entitled)|access|\btier\b|\bplan\b", text + " " + code, re.I):
            return ModelError("permission_error", NOT_COVERED)
        return super().wrong(error, status, after)

    def translate(self, body, session):
        out = super().translate(body, session)
        for t in out.get("tools", ()):
            t["parameters"] = plain(t["parameters"])
        return out

    # -- models

    def _get(self, path):
        conn, response = self._open("GET", path, timeout=20)
        with contextlib.closing(conn):
            if response.status != 200:
                raise self._error(response)
            return read(response)

    def models(self):
        """Newest first."""
        try:
            found = [dict(m, id=m.get("id") or m.get("model")) for m in self._get("/models")["data"]]
        except (KeyError, TypeError, AttributeError, ValueError):
            raise ModelError("connection", "xAI answered, but not with a list of models.")
        out = []
        for m in found:
            if not isinstance(m["id"], str) or re.search(r"multi-agent|imagine|image|video|voice", m["id"]) or (m.get("api_backend") or m.get("backend") or "responses").lower() not in ("responses", "chat", "language"):
                continue  # those that don't write, or don't take tools
            one, room = {"id": m["id"], "name": m.get("name") or " ".join(w.capitalize() for w in m["id"].split("-"))}, m.get("context_window") or m.get("context_length")
            if number(room, 0):
                one["context"] = int(room)
            efforts = [e.get("value") if isinstance(e, dict) else e for e in m.get("reasoning_efforts") or ()]
            if any(e in EFFORTS for e in efforts):
                one["efforts"] = [e for e in EFFORTS if e in efforts]
            if m.get("input_modalities") and "image" not in m["input_modalities"]:
                one["blind"] = True
            out.append(one)
        age = lambda m: float((re.search(r"^grok-(\d+(\.\d+)?)", m["id"]) or [0, 0])[1])  # 4.20 is older than 4.3
        return sorted(out, key=age, reverse=True)

    def usage(self):
        """How much of the plan is used. xAI names the share itself, or an amount and its limit."""
        got = self._get("/billing?format=credits").get("config") or {}
        value = lambda *names: next((got[n].get("val") if isinstance(got[n], dict) else got[n] for n in names if got.get(n) is not None), None)
        period = got.get("currentPeriod") or got.get("current_period") or {}
        share, used, most, end = value("creditUsagePercent", "credit_usage_percent"), value("used"), value("monthlyLimit", "monthly_limit"), period.get("end") or value("billingPeriodEnd", "billing_period_end")
        try:
            part = float(share) / 100 if share is not None else float(used or 0) / float(most)
        except (TypeError, ValueError, ZeroDivisionError):
            raise ModelError("none", "xAI doesn't tell how much of this plan is used.")
        name = "seven_day" if str(period.get("type", "")).endswith("WEEKLY") else "month"
        return {"windows": {name: {"utilization": min(max(part, 0), 1), "resets_at": moment(end), "updated": time.time()}}}


def number(value, otherwise):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else otherwise


def inside(token):
    """What a token says. It comes straight from xAI over an encrypted connection, so its signature adds nothing."""
    try:
        raw = token.split(".")[1]
        found = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        return found if isinstance(found, dict) else {}
    except (AttributeError, IndexError, ValueError):
        return {}


def plain(rules):
    """A tool's rules without "pattern" and "format". xAI turns the rules into a grammar, in which these two can break the whole
    request. Tools of MCP servers often have them. A property that is called so stays."""
    if isinstance(rules, list):
        return [plain(r) for r in rules]
    if not isinstance(rules, dict):
        return rules
    out = {}
    for k, v in rules.items():
        if k in ("properties", "$defs", "definitions", "patternProperties") and isinstance(v, dict):
            out[k] = {name: plain(r) for name, r in v.items()}
        elif k in ("enum", "const", "default", "examples", "required"):
            out[k] = v
        elif k not in ("pattern", "format") or not isinstance(v, str):
            out[k] = plain(v)
    return out
