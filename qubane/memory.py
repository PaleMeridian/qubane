"""Memory buckets: texts that the model keeps between chats, each with a purpose and a hard limit.

A bucket is used in the chats you connect it to, or in every chat. When there are several, changes are made one after
the other, and a chat that hasn't seen the newest text gets it with its next message."""

import re
import secrets
import threading

from .sandbox import SandboxError

LEAST, MOST = 200, 200000
TOLD = re.compile(r'^\[Memory "([\w .,&+()\'/-]{1,40})"(?:, version (\d+)| (isn\'t connected))')


class Buckets:
    def __init__(self, store):
        self.store, self.lock = store, threading.RLock()

    def get(self, bid):
        b = next((b for b in self.store.buckets() if b["id"] == bid), None)
        if not b:
            raise SandboxError("That memory bucket isn't there any more.")
        return b

    def of(self, cid):
        """The buckets a chat uses."""
        return [b for b in self.store.buckets() if b["everywhere"] or cid in b["chats"]]

    def shown(self):
        """For the page."""
        titles = {c["id"]: c["title"] for c in self.store.chats()}
        return [dict({k: b[k] for k in ("id", "name", "about", "most", "chats", "version", "changed")}, everywhere=bool(b["everywhere"]), size=len(b["text"]), titles=[titles[c] for c in b["chats"] if c in titles]) for b in self.store.buckets()]

    def _values(self, name, about, most):
        name, about = " ".join(str(name or "").split()), " ".join(str(about or "").split())
        if not re.fullmatch(r"[\w .,&+()'/-]{1,40}", name):
            raise SandboxError("The name can have up to 40 letters, digits and simple signs.")
        if len(about) > 500:
            raise SandboxError("What it's for can be up to 500 characters.")
        if not isinstance(most, int) or isinstance(most, bool) or not LEAST <= most <= MOST:
            raise SandboxError("The limit must be between %d and %d characters." % (LEAST, MOST))
        return name, about, most

    def _free(self, name, but=None):
        if any(b["name"].casefold() == name.casefold() and b["id"] != but for b in self.store.buckets()):
            raise SandboxError("There is a bucket with that name already.")

    def make(self, name, about="", most=8000):
        with self.lock:
            name, about, most = self._values(name, about, most)
            self._free(name)
            bid = secrets.token_hex(4)
            self.store.add_bucket(bid, name, about, most)
        return bid

    def edit(self, bid, version=None, **changes):
        """From the page. version: what the text was when you began to change it."""
        with self.lock:
            b = self.get(bid)
            name, about, most = self._values(changes.get("name", b["name"]), changes.get("about", b["about"]), changes.get("most", b["most"]))
            self._free(name, bid)
            values = {"name": name, "about": about, "most": most}
            if "text" in changes:
                text = str(changes["text"]).replace("\r\n", "\n").strip("\n")
                if text != b["text"]:
                    if version is not None and version != b["version"]:
                        raise SandboxError("The model changed this memory while you had it open. Copy what you wrote, then open it again.")
                    if len(text) > most:
                        raise SandboxError("That is %d characters, and the limit is %d." % (len(text), most))
                    values["text"] = text
            if "everywhere" in changes:
                values["everywhere"] = int(bool(changes["everywhere"]))
            self.store.set_bucket(bid, by="you", **values)

    def connect(self, cid, bid, on=True):
        with self.lock:
            if self.get(bid)["everywhere"]:
                raise SandboxError("Every chat uses this bucket already.")
            self.store.use_bucket(bid, cid, on)

    def restore(self, bid, n):
        with self.lock:
            b = self.get(bid)
            old = next((t for t in self.store.bucket_texts(bid) if t["id"] == n), None)
            if not old:
                raise SandboxError("That earlier text isn't there any more.")
            if len(old["text"]) > b["most"]:
                raise SandboxError("That text is %d characters, and the limit is now %d." % (len(old["text"]), b["most"]))
            self.store.set_bucket(bid, by="you", text=old["text"])

    def delete(self, bid):
        with self.lock:
            self.get(bid)
            self.store.delete_bucket(bid)

    # -- for the model

    @staticmethod
    def note(b):
        return '[Memory "%s", version %d: %d of %d characters.%s]\n%s\n[End of memory "%s"]' % (
            b["name"], b["version"], len(b["text"]), b["most"], " What it's for: " + b["about"] if b["about"] else "", b["text"] or "(empty)", b["name"])

    @staticmethod
    def told(texts):
        """What a conversation says about buckets: {name: the version it knows, or None when it was taken away}."""
        out = {}
        for text in texts:
            m = TOLD.match(text)
            if m:
                out[m.group(1)] = int(m.group(2)) if m.group(2) else None
        return out

    def news(self, cid, texts):
        """Notes on what the conversation doesn't know yet."""
        told, have = self.told(texts), self.of(cid) if cid else []
        out = [self.note(b) for b in have if told.get(b["name"]) != b["version"]]
        names = {b["name"] for b in have}
        return out + ["[Memory \"%s\" isn't connected to this chat any more. Go on without it.]" % n for n, v in told.items() if v is not None and n not in names]

    def change(self, cid, name, new, old, known):
        """The model changes a bucket. known: the version it has seen. Returns (what to tell the model, what the page shows)."""
        with self.lock:
            have = self.of(cid)
            b = next((b for b in have if b["name"].casefold() == " ".join(name.split()).casefold()), None)
            if not b:
                raise SandboxError("There is no memory bucket %s in this chat.%s" % (name, " There is: %s." % ", ".join(x["name"] for x in have) if have else " The user hasn't connected any."))
            text = b["text"]
            if old:
                count = text.count(old)
                if count != 1:
                    raise SandboxError("old %s in %s. This is what it says now:\n%s" % ("occurs %d times" % count if count else "was not found", b["name"], self.note(b)))
                after = text.replace(old, new)
                if not new:
                    after = re.sub(r"\n{3,}", "\n\n", after)
            elif not new.strip():
                raise SandboxError("There is nothing to save. To delete something, give it as old.")
            else:
                after = text + ("\n" if text else "") + new.strip("\n")
            after = after.strip("\n")
            if len(after) > b["most"] and len(after) >= len(text):  # with a lower limit than before, getting shorter is always fine
                raise SandboxError("Not saved: that would be %d characters, and the limit of %s is %d. Shorten, merge or delete entries first." % (len(after), b["name"], b["most"]))
            self.store.set_bucket(b["id"], by="claude", text=after)
            now = self.get(b["id"])
        head = self.note(now).split("\n", 1)[0]
        if known != b["version"]:  # another chat changed it meanwhile
            return self.note(now) + "\nSaved. It was changed from elsewhere since you saw it, so this is all of it now.", {"bucket": b["name"], "size": len(after), "most": b["most"]}
        return head + "\nSaved.", {"bucket": b["name"], "size": len(after), "most": b["most"]}
