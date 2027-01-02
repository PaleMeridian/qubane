"""Skills: folders with instructions (SKILL.md) and whatever files these need. The format is the one Claude Code uses.

They are kept in ~/qubane/skills, one folder each, so you can also add and change them there. A chat sees copies of the
ones it may use, read-only at /skills. The model knows the names and descriptions of those it may start by itself; the
others only come in when you type /name."""

import base64
import binascii
import contextlib
import hashlib
import io
import json
import os
import posixpath
import re
import shutil
import stat
import tempfile
import threading
import zipfile

from .sandbox import SandboxError

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
MOST_BYTES, MOST_FILES, MOST_TEXT = 50 << 20, 2000, 100000
AUTO = ("claude", "you", "off")  # who starts it: the model or you, only you, nobody


class Exists(Exception):
    """There is a skill with this name already."""


class Changed(Exception):
    """A skill isn't as it was when you began to change it."""


def parse(text):
    """The lines at the top of SKILL.md between two ---, and the text below. Only what skills use of YAML is understood."""
    text = text.lstrip("\ufeff").replace("\r\n", "\n")
    m = re.match(r"---[ \t]*\n(.*?)(?:^|\n)---[ \t]*(?:\n|\Z)", text, re.S)
    if not m:
        return [], text.strip("\n")
    fields = []  # [name, value, the lines it was written in]
    for line in m.group(1).split("\n"):
        key = re.match(r"([A-Za-z][\w-]*):(?:\s+(.*))?$", line)
        if key:
            fields.append([key.group(1), (key.group(2) or "").strip(), [line]])
        elif fields:
            fields[-1][2].append(line)
    for f in fields:
        more = [line.strip() for line in f[2][1:]]
        if re.fullmatch(r"[|>][+-]?\d*", f[1]):
            f[1] = ("\n" if f[1][0] == "|" else " ").join(more).strip()
            continue  # nothing in it has a meaning of its own
        elif more and any(more):
            f[1] = " ".join([f[1]] + more).strip()
        if f[1][:1] == '"' and f[1][-1:] == '"' and len(f[1]) > 1:
            with contextlib.suppress(ValueError):
                f[1] = str(json.loads(f[1]))
        elif f[1][:1] == "'" and f[1][-1:] == "'" and len(f[1]) > 1:
            f[1] = f[1][1:-1].replace("''", "'")
        else:
            f[1] = re.sub(r"\s+#.*", "", f[1]) if "\n" not in f[1] else f[1]
    return fields, text[m.end():].strip("\n")


def compose(old, name, description, body):
    """SKILL.md again, with another name, description and text. Other lines at the top stay as they were."""
    kept = [line for f in parse(old)[0] if f[0] not in ("name", "description") for line in f[2]]
    return "\n".join(["---", "name: " + name, "description: " + json.dumps(" ".join(description.split()), ensure_ascii=False), *kept, "---", "", body.strip("\n"), ""])


def clean_name(text):
    return re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9]+", "-", str(text).lower())).strip("-")[:64].strip("-")


class Skills:
    def __init__(self, box):
        self.box, self.store = box, box.store
        self.at, self.lock = os.path.join(box.settings.data, "skills"), threading.RLock()

    # -- what there is

    def _text(self, name):
        path = os.path.join(self.at, name, "SKILL.md")
        if not NAME.fullmatch(name) or not os.path.isfile(path) or os.path.realpath(path) != os.path.join(os.path.realpath(self.at), name, "SKILL.md"):
            return None
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(MOST_TEXT + 1)[:MOST_TEXT]

    def get(self, name):
        """One skill, or None."""
        text = self._text(name)
        if text is None:
            return None
        fields, body = parse(text)
        top = {f[0]: f[1] for f in fields}
        auto = self.store.skill_autos().get(name) or ("you" if top.get("disable-model-invocation", "").lower() == "true" else "claude")
        return {"name": name, "about": " ".join(top.get("description", "").split())[:1024], "auto": auto, "text": body}

    def all(self):
        if not os.path.isdir(self.at):
            return []
        return [s for n in sorted(os.listdir(self.at)) if (s := self.get(n))]

    def files(self, name):
        """Everything in it besides SKILL.md."""
        folder, out = os.path.join(self.at, name), []
        for where, folders, names in os.walk(folder):
            folders.sort()
            out += [os.path.relpath(os.path.join(where, n), folder) for n in sorted(names)]
        return [p for p in out if p != "SKILL.md"][:MOST_FILES]

    def listed(self):
        """What the model is told about the skills it may start by itself. None: there aren't any."""
        lines = ["- %s: %s" % (s["name"], s["about"] or "(no description)") for s in self.all() if s["auto"] == "claude"]
        return "\n".join(lines) or None

    # -- adding and changing

    def _check(self, name, text):
        if not NAME.fullmatch(name):
            raise SandboxError("A skill's name can have small letters, digits and hyphens, such as weekly-report.")
        fields, body = parse(text)
        if not any(f[0] == "description" and f[1] for f in fields):
            raise SandboxError("%s has no description. It says what the skill does and when to use it, at the top of SKILL.md:\n---\nname: %s\ndescription: ...\n---" % (name, name))
        if not body.strip():
            raise SandboxError("%s has no instructions." % name)
        if len(text) > MOST_TEXT:
            raise SandboxError("SKILL.md can be up to %d characters. Put the rest in files beside it." % MOST_TEXT)

    def version(self, name):
        return hashlib.sha256((self._text(name) or "").encode()).hexdigest()

    def save(self, name, about, body, before=None, seen=None):
        """Write a skill's instructions, from the page. before: its name until now. seen: its version when you began. Its other files stay."""
        name = clean_name(name)
        with self.lock:
            old = self._text(before) if before else ""
            if before and old is None:
                raise SandboxError("That skill isn't there any more.")
            if seen and seen != self.version(before):
                raise Changed("This skill was changed from elsewhere while you had it open.")
            text = compose(old, name, about, body)
            self._check(name, text)
            if name != before and os.path.lexists(os.path.join(self.at, name)):
                raise Exists("There is a skill called %s already." % name)
            if before and before != name:
                os.rename(os.path.join(self.at, before), os.path.join(self.at, name))
                self.store.rename_skill(before, name)
            os.makedirs(os.path.join(self.at, name), exist_ok=True)
            write(os.path.join(self.at, name, "SKILL.md"), text.encode())
        return name

    def add(self, files, replace=False):
        """files: {path: (bytes, can it be run)}. One skill, or several folders with one each. Returns their names."""
        files = tidy(files)
        if len(files) > MOST_FILES or sum(len(d) for d, _ in files.values()) > MOST_BYTES:
            raise SandboxError("A skill can have up to %d files and %d MB." % (MOST_FILES, MOST_BYTES >> 20))
        tops = sorted({posixpath.dirname(p) for p in files if posixpath.basename(p).lower() == "skill.md"}, key=len)
        tops = [t for n, t in enumerate(tops) if not any(t.startswith(o + "/") or o == "" for o in tops[:n])]  # not one that's inside another
        if not tops:
            raise SandboxError("There is no SKILL.md in it. That file has the instructions, and every skill needs one.")
        found = {}
        for top in tops:
            inside = {p[len(top) + 1 if top else 0:]: v for p, v in files.items() if not top or p.startswith(top + "/")}
            main = next(p for p in inside if p.lower() == "skill.md")
            inside["SKILL.md"] = inside.pop(main)
            text = inside["SKILL.md"][0].decode("utf-8", "replace")
            name = clean_name(next((f[1] for f in parse(text)[0] if f[0] == "name"), "") or posixpath.basename(top))
            if not name:
                raise SandboxError("The skill has no name. Add one at the top of its SKILL.md:\n---\nname: my-skill\ndescription: ...\n---")
            self._check(name, text)
            found[name] = inside
        with self.lock:
            there = [n for n in found if os.path.lexists(os.path.join(self.at, n))]
            if there and not replace:
                raise Exists("There is a skill called %s already." % " and ".join(there))
            os.makedirs(self.at, exist_ok=True)
            for name, inside in found.items():
                new = tempfile.mkdtemp(prefix=".new-", dir=self.at)
                try:
                    for path, (data, runs) in inside.items():
                        target = os.path.join(new, *path.split("/"))
                        os.makedirs(os.path.dirname(target), exist_ok=True)
                        write(target, data, 0o755 if runs else 0o644)
                    os.chmod(new, 0o755)
                    old = os.path.join(self.at, name)
                    if os.path.lexists(old):
                        gone = tempfile.mkdtemp(prefix=".old-", dir=self.at)
                        os.rename(old, os.path.join(gone, "x"))
                        os.rename(new, old)
                        shutil.rmtree(gone, ignore_errors=True)
                    else:
                        os.rename(new, old)
                except OSError as e:
                    shutil.rmtree(new, ignore_errors=True)
                    raise SandboxError("The skill %s could not be saved: %s" % (name, e))
        return sorted(found)

    def look(self, files):
        """Check a skill that the model wrote, without adding it. files: tidied, so that what you're shown is what is added.
        Returns its name and what it's for."""
        found = {p: v for p, v in files.items() if posixpath.basename(p).lower() == "skill.md"}
        if "SKILL.md" not in found:
            raise SandboxError("There is no SKILL.md in that folder.")
        if sum(len(d) for d, _ in files.values()) > 5 << 20:
            raise SandboxError("A proposed skill can be up to 5 MB.")
        text = found["SKILL.md"][0].decode("utf-8", "replace")
        top = {f[0]: f[1] for f in parse(text)[0]}
        name = clean_name(top.get("name", ""))
        if not name:
            raise SandboxError("The skill needs a name, at the top of SKILL.md.")
        self._check(name, text)
        return [name], " ".join(top["description"].split())[:1024]

    def delete(self, name):
        with self.lock:
            if not NAME.fullmatch(name) or not os.path.lexists(os.path.join(self.at, name)):
                raise SandboxError("That skill isn't there any more.")
            shutil.rmtree(os.path.join(self.at, name))
            self.store.set_skill_auto(name, None)

    def set_auto(self, name, auto):
        if auto not in AUTO or not self.get(name):
            raise SandboxError("That skill isn't there any more.")
        self.store.set_skill_auto(name, auto)

    # -- what a chat sees at /skills

    def folder(self, cid):
        return os.path.join(self.box._dir(cid), "skills")

    def lend(self, cid):
        """Bring a chat's copies up to date: the skills the model may start, and those you started in this chat. Its container
        shows this folder read-only, so changes show at once."""
        chat = self.store.chat(cid)
        with self.lock:
            used = json.loads(chat["skills"]) if chat else []
            want = {s["name"] for s in self.all() if s["auto"] == "claude" or s["auto"] == "you" and s["name"] in used}
            at = self.folder(cid)
            os.makedirs(at, exist_ok=True)
            for name in os.listdir(at):
                if name not in want:
                    shutil.rmtree(os.path.join(at, name), ignore_errors=True)
            for name in want:
                copy(os.path.join(self.at, name), os.path.join(at, name))

    def started(self, cid, name):
        """You started it in this chat, so its files belong there."""
        with self.lock:
            used = json.loads(self.store.chat(cid)["skills"])
            if name not in used:
                self.store.update(cid, skills=json.dumps(used + [name]))

    def instructions(self, skill, given="", files=True):
        """What the model gets when a skill starts. files: whether it has a container to open them in."""
        text, others = skill["text"], self.files(skill["name"])
        if "$ARGUMENTS" in text:
            text = text.replace("$ARGUMENTS", given)
        more = "\n\n[Its files are in /skills/%s, read-only: %s%s. Paths in the instructions start there. Copy what you need to change.]" % (skill["name"], ", ".join(others[:40]), " and %d more" % (len(others) - 40) if len(others) > 40 else "") if others and files else ""
        return text + more


def tidy(files):
    """The files with their paths as they will be, without what doesn't belong in a skill."""
    out, seen = {}, set()
    for path, v in files.items():
        p = posixpath.normpath(path.replace("\\", "/")).lstrip("/")
        if p in ("", ".", "..") or p.startswith("../") or re.search(r"(^|/)(\.git|__MACOSX|\.DS_Store|__pycache__)(/|$)", p):
            continue
        if re.search(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", p):
            raise SandboxError("A file in it has a name that isn't allowed: %s" % json.dumps(path)[:200])
        if p.casefold() in seen:
            raise SandboxError("Two files in it have the same name: %s" % p[:200])
        seen.add(p.casefold())
        out[p] = v
    return out


def write(path, data, mode=0o644):
    new = path + ".new"
    with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "wb") as f:
        f.write(data)
    os.chmod(new, mode)
    os.replace(new, path)


def copy(source, target):
    """Make target the same as source, touching only what differs. Links aren't followed or copied."""
    wanted = {"": None}
    total = 0
    for where, folders, names in os.walk(source):
        inside = os.path.relpath(where, source).replace(".", "", 1) if where == source else os.path.relpath(where, source)
        for n in folders + names:
            path, info = os.path.join(inside, n), os.lstat(os.path.join(where, n))
            total += info.st_size
            if len(wanted) > MOST_FILES * 2 or total > MOST_BYTES * 2:
                break
            if stat.S_ISDIR(info.st_mode):
                wanted[path] = None
            elif stat.S_ISREG(info.st_mode):
                wanted[path] = info
    for where, folders, names in os.walk(target, topdown=False):
        for n in folders + names:
            path = os.path.join(where, n)
            inside = os.path.relpath(path, target)
            if inside not in wanted or (wanted[inside] is None) != (os.path.isdir(path) and not os.path.islink(path)):
                shutil.rmtree(path) if os.path.isdir(path) and not os.path.islink(path) else os.remove(path)
    for path, info in wanted.items():
        to = os.path.join(target, path) if path else target
        if info is None:
            os.makedirs(to, exist_ok=True)
            os.chmod(to, 0o755)
            continue
        with contextlib.suppress(FileNotFoundError):
            now = os.stat(to)
            if (now.st_size, now.st_mtime_ns, now.st_mode & 0o111) == (info.st_size, info.st_mtime_ns, info.st_mode & 0o111):
                continue
            os.remove(to)
        with contextlib.suppress(FileNotFoundError):  # it was deleted just now
            shutil.copy2(os.path.join(source, path), to)
            os.chmod(to, 0o755 if info.st_mode & 0o111 else 0o644)


def unpack(name, data):
    """The files of an upload: a zip (also called .skill), or one SKILL.md."""
    if not zipfile.is_zipfile(io.BytesIO(data)):
        if name.lower().endswith((".zip", ".skill")):
            raise SandboxError("%s isn't a zip file that can be read." % name)
        return {"SKILL.md": (data, False)}
    out, size = {}, 0
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for entry in z.infolist():
            if entry.is_dir() or stat.S_ISLNK(entry.external_attr >> 16):
                continue
            size += entry.file_size
            if len(out) >= MOST_FILES or size > MOST_BYTES:
                raise SandboxError("A skill can have up to %d files and %d MB." % (MOST_FILES, MOST_BYTES >> 20))
            try:
                with z.open(entry) as f:
                    out[entry.filename] = (f.read(entry.file_size + 1)[:entry.file_size], bool(entry.external_attr >> 16 & 0o111))
            except (RuntimeError, zipfile.BadZipFile, NotImplementedError, OSError) as e:
                raise SandboxError("%s can't be unpacked: %s" % (name, e))
    return out


def from_page(files):
    """[{path, data}] as the page sends them."""
    out = {}
    try:
        for f in files:
            data, name = base64.b64decode(f["data"], validate=True), str(f["path"])
            if len(files) == 1 and "/" not in name:
                return unpack(name, data)
            out[name] = (data, data[:2] == b"#!")  # Windows doesn't know which files are programs
    except (KeyError, TypeError, binascii.Error):
        raise SandboxError("A file didn't arrive completely.")
    return out
