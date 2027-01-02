"""\"Review changes\": the model works on a layer over the real folder, and only what you approve is written to it.

Everything in the layer is the model's and can be anything: links, odd names, files that change while they are read.
So the real folder is only ever touched through opened folders, never following a link, and by Qubane itself,
not by the root helper."""

import contextlib
import ctypes
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess

MOST_MB = 200          # no more than this is looked at in one review
MOST_TEXT = 5 << 20    # larger files are applied, but their difference isn't shown
MOST_PICTURE = 40 << 20
MOST_MOVED = 5000      # files of a deleted folder that are looked for elsewhere
PICTURE = re.compile(r"\.(png|jpe?g|gif|webp|bmp|avif|ico)$", re.I)
SHOWN = 400000         # characters of one difference
RESERVED = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d)(\.|$)", re.I)


def inside(root, path, flags=os.O_RDONLY, how=0x08 | 0x04 | 0x02):
    """Open something below an opened folder. Refuses links anywhere on the way, and paths that lead out (beneath, no links, no magic links)."""
    libc = ctypes.CDLL(None, use_errno=True)
    asked = (ctypes.c_uint64 * 3)(flags | os.O_CLOEXEC, 0, how)
    fd = libc.syscall(437, root, os.fsencode(path or "."), ctypes.byref(asked), ctypes.sizeof(asked))
    if fd < 0:
        n = ctypes.get_errno()
        raise OSError(n, os.strerror(n), path)
    return fd


@contextlib.contextmanager
def parent(root, path, make=False):
    """The opened folder something is in, and its name there."""
    *folders, name = path.split("/")
    fd = inside(root, "")
    try:
        for part in folders:
            if make:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o755, dir_fd=fd)
            new = inside(fd, part, os.O_RDONLY | os.O_DIRECTORY)
            os.close(fd)
            fd = new
        yield fd, name
    finally:
        os.close(fd)


def contents(root, path):
    """A fingerprint of everything in a folder: names, sizes and times. Also tells whether there is a git history in it."""
    sum_, count, git = hashlib.sha256(), 0, False
    fd = inside(root, path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for here, dirs, files, at in os.fwalk(".", dir_fd=fd):
            dirs.sort()
            git = git or ".git" in dirs or ".git" in files
            for name in sorted(files):
                info = os.stat(name, dir_fd=at, follow_symlinks=False)
                sum_.update(("%s/%s\0%d\0%d\n" % (here, name, info.st_size, info.st_mtime_ns)).encode("utf-8", "surrogateescape"))
                count += 1
            sum_.update(("%s/\n" % here).encode("utf-8", "surrogateescape"))
    finally:
        os.close(fd)
    return sum_.hexdigest(), count, git


def look(root, path, deep=False):
    """What is really there now: None, or [kind, size, time of the last change]. deep: for a folder also what is in it."""
    try:
        with parent(root, path) as (fd, name):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as e:
        return ["unreadable: %s" % os.strerror(e.errno), 0, 0]
    kind = "file" if stat.S_ISREG(info.st_mode) else "folder" if stat.S_ISDIR(info.st_mode) else "link" if stat.S_ISLNK(info.st_mode) else "other"
    if deep and kind == "folder":
        try:
            return [kind, *contents(root, path)[:2]]
        except OSError as e:
            return ["unreadable: %s" % os.strerror(e.errno), 0, 0]
    return [kind, info.st_size if kind == "file" else 0, info.st_mtime_ns if kind in ("file", "link") else 0]


def read(root, path, most):
    fd = inside(root, path, os.O_RDONLY | os.O_NONBLOCK)
    with open(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise OSError("not a file")
        return f.read(most + 1)


def alike(a, b, path, other=None):
    """Do two opened folders have the same file there? other: its path in the second one, when that's different."""
    with open(inside(a, path, os.O_RDONLY | os.O_NONBLOCK), "rb") as x, open(inside(b, other or path, os.O_RDONLY | os.O_NONBLOCK), "rb") as y:
        while True:
            one, two = x.read(1 << 20), y.read(1 << 20)
            if one != two:
                return False
            if not one:
                return True


def alike_in(layer, real, path, to):
    """The same for a real file and one in the chat's view of the folder."""
    fd = os.open(layer, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return alike(real, fd, path, to)
    finally:
        os.close(fd)


def in_git(path, windows):
    if windows:  # there .GIT is the same, and so is its short name
        return any(re.fullmatch(r"\.git|git~\d+", p.rstrip(". "), re.I) for p in path.split("/"))
    return ".git" in path.split("/")


def files_in(root, path):
    """The files in a folder with their sizes, or None when there is something in it that can't simply be moved."""
    out = {}
    with contextlib.suppress(OSError):
        fd = inside(root, path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for here, dirs, files, at in os.fwalk(".", dir_fd=fd):
                if ".git" in dirs + files or len(out) + len(files) > MOST_MOVED:
                    return None
                for name in files + dirs:
                    info = os.stat(name, dir_fd=at, follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode):
                        out[os.path.normpath(os.path.join(here, name))] = info.st_size
                    elif not stat.S_ISDIR(info.st_mode):
                        return None
            return out
        finally:
            os.close(fd)
    return None


def moves(real, gone, new, same, taken):
    """What was only renamed or moved: [(from, to, is it a folder, [the new files])]. gone: paths that were deleted.
    new: {path: size} of the new files. same(old, new) tells whether their contents are the same. taken(path): is there
    something with that name in the real folder?"""
    out, new = [], dict(new)
    files = {}
    for path in sorted(gone):
        info = look(real, path)
        if info and info[0] == "file":
            files[path] = info[1]
        elif info and info[0] == "folder" and (inner := files_in(real, path)):
            some = max(inner, key=lambda p: (inner[p], p))
            for to in sorted(p[:-len(some) - 1] for p in new if p.endswith("/" + some) and new[p] == inner[some]):
                there = {p: to + "/" + p for p in inner}
                if to != path and not taken(to) and all(new.get(t) == inner[p] for p, t in there.items()) and all(same(path + "/" + p, t) for p, t in there.items()):
                    out.append((path, to, True, sorted(there.values())))
                    for t in there.values():
                        del new[t]
                    break
    sizes = {}
    for p, size in new.items():
        sizes.setdefault(size, []).append(p)
    for path, size in files.items():
        name, home = os.path.basename(path), os.path.dirname(path)
        there = sorted(sizes.get(size, ()), key=lambda p: (os.path.basename(p) != name, os.path.dirname(p) != home, p))
        to = next((p for p in there if (size or os.path.basename(p) == name) and same(path, p)), None)
        if to:
            sizes[size].remove(to)
            out.append((path, to, False, [to]))
    return out


def was_folder(real, path, old, to):
    """Was this folder in the one that was renamed from old to to?"""
    return path.startswith(to + "/") and (look(real, old + path[len(to):]) or [0])[0] == "folder"


def twins(gone, windows):
    """Windows doesn't tell Photo.jpg from photo.jpg. So when only that changed, the old file seems to be there under the new
    name. Returns what tells whether a path is such a case."""
    old = {p.casefold(): p for p in gone} if windows else {}

    def twin(path):
        parts = path.split("/")
        return any(old.get(q.casefold(), q) != q for q in ("/".join(parts[:n]) for n in range(1, len(parts) + 1))) if old else False
    return twin


ODD = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200b\u200e\u200f\u2028-\u202e\u2060-\u2069\ufeff\ud800-\udfff\u00ad\u115f\u1160\u180e\u3164\uffa0\U000e0000-\U000e01ef]")


def visible(text):
    """Signs that hide something or change the order on the screen, made visible."""
    return ODD.sub(lambda m: "\u27e8U+%04X\u27e9" % ord(m.group()), text)


def bad_name(path, windows):
    """Why something with this path can't be written, or None."""
    if any(p in ("", ".", "..") for p in path.split("/")):
        return "This isn't a usable path."
    if windows:
        for part in path.split("/"):
            if re.search(r'[<>:"|?*\\\x00-\x1f]', part) or part[-1] in ". " or RESERVED.match(part) or any(0xDC80 <= ord(c) <= 0xDCFF for c in part):
                return "Windows can't store this name."
    return None


class Reviews:
    """box is the Sandbox. Snapshots are kept in the chat's own folder, one for each shared folder."""

    def __init__(self, box):
        self.box, self.compared = box, {}

    def _raw(self, cid, name, megabytes=0):
        r = self.box._ask_root("review-list", cid, name, megabytes, timeout=600)
        out, at = [], 0
        while at < len(r):
            end = r.index(b"\n", at)
            entry = json.loads(r[at:end])
            at = end + 1
            if entry.get("content"):
                entry["data"] = r[at:at + entry["size"]]
                at += entry["size"]
            out.append(entry)
        # What you approved or took back can't leave the layer while a program uses the folder. It is no change any more.
        settled = {(path, stamp) for d in self._drops(cid, name) for path, stamp in d["seen"].items()}
        return [e for e in out if (e["path"], e.get("stamp")) not in settled]

    def _drops(self, cid, name):
        return [d for f in self.box.store.folders(cid) if f["name"] == name for d in json.loads(f["drops"]) if isinstance(d, dict)]

    @contextlib.contextmanager
    def _real(self, folder, write=False):
        """The real folder, opened. Reading also works when the Windows drive isn't mounted in WSL."""
        place = self.box._seen_at(folder["kind"], folder["path"])
        if place is None:
            if write:
                raise OSError("The drive %s isn't mounted in WSL, so Qubane can't write there." % folder["path"][:2])
            place = "/run/qubane/%s/stage/%s" % (folder["chat"], folder["name"])
        # No links on the whole way: another chat may be able to change a folder above this one.
        try:
            fd = inside(-100, place, os.O_RDONLY | os.O_DIRECTORY, 0x04 | 0x02)
        except OSError:
            raise OSError("%s isn't there any more, or it's a link now." % folder["path"])
        try:
            yield fd
        finally:
            os.close(fd)

    def note(self, cid, folder):
        """Remember what each newly changed file is like in the real folder now, to notice when you change it too.
        Returns how many files are different."""
        name, folder = folder["name"], dict(folder, chat=cid)
        base, found, new = self.box.store.base(cid, name), set(), False
        windows = folder["kind"] == "windows"
        stored, layer, copied, had, compared = None, "/run/qubane/%s/shared/%s" % (cid, name), 0, self.compared.get((cid, name), {}), {}
        with contextlib.suppress(OSError):  # this drive can't be under a layer, so the model works on a copy from this moment
            copied = os.stat(self.box._dir(cid, "changes", name, "base", "")).st_ctime_ns

        def same(path, size, stamp):
            """Is it like the real file? Seen through the chat's view of the folder, which Qubane can read too."""
            nonlocal stored
            now = look(real, path)
            if not now or now[0] != "file" or now[1] != size:
                return False
            key = [stamp, now]
            if had.get(path, [None])[0] == key:  # large ones aren't read again after every step
                compared[path] = had[path]
                return had[path][1]
            try:
                if not os.path.ismount(layer):  # the container isn't running, so ask for what is in the layer itself
                    if stored is None:
                        stored = {e["path"]: e["data"] for e in self._raw(cid, name, MOST_MB) if e.get("content")}
                    result = path in stored and read(real, path, size) == stored[path]
                else:
                    result = alike_in(layer, real, path, path)
            except OSError:
                return False
            compared[path] = [key, result]
            return result

        def runs_now(e):
            return bool(e["mode"] & 0o111) and not windows and not self._runs(real, e["path"])
        with self._real(folder) as real:
            entries, then = self._raw(cid, name), {d["path"]: d["real"] for d in self._drops(cid, name) if "real" in d}  # The model still sees what it was like when you reviewed it
            homes = {os.path.dirname(e["path"]) for e in entries}
            gone = [e["path"] for e in entries if e["kind"] == "gone" and not in_git(e["path"], windows)]
            twin = twins(gone, windows)
            for e in entries:
                if e["kind"] == "more" or in_git(e["path"], windows):
                    continue
                if twin(e["path"]) and e["kind"] == "file":
                    found.add(e["path"])
                    continue
                if e["kind"] == "folder" and (e["path"] in homes or look(real, e["path"])) or e["kind"] == "gone" and not look(real, e["path"]) or e["kind"] == "file" and same(e["path"], e["size"], e.get("stamp")) and not runs_now(e):
                    continue  # nothing to review: a folder with changes in it, the same file, or one that both deleted
                found.add(e["path"])
                if e["path"] not in base:
                    now = look(real, e["path"], deep=e["kind"] == "gone")
                    if copied and now and isinstance(now[2], int) and now[0] != "folder" and now[2] > copied:
                        now = ["changed after it was copied for the model", 0, 0]
                    base[e["path"]], new = then.get(e["path"], now), True

            homes = [e["path"] for e in entries if e["kind"] == "folder" and e["fresh"] and (look(real, e["path"]) or [0])[0] == "folder"]
            for path in self._missing(real, homes, {e["path"]: e["kind"] for e in entries}, windows) if homes and not any(e["kind"] == "more" for e in entries) else ():
                found.add(path)
                if path not in base:
                    base[path], new = look(real, path, deep=True), True

            def moved(old, to):
                key = [stamps.get(to), look(real, old)]
                if had.get((old, to), [None])[0] != key:
                    try:
                        if os.path.ismount(layer):
                            result = alike_in(layer, real, old, to)
                        else:
                            result = to in stored and read(real, old, len(stored[to])) == stored[to]
                    except OSError:
                        result = False
                    had[old, to] = [key, result]
                compared[old, to] = had[old, to]
                return had[old, to][1]
            fresh = {e["path"]: e["size"] for e in entries if e["kind"] == "file" and e["path"] in found and (twin(e["path"]) or not look(real, e["path"]))}
            stamps = {e["path"]: e.get("stamp") for e in entries}
            gone = [p for p in gone if p in found]
            if gone and fresh and not os.path.ismount(layer) and stored is None:
                stored = {e["path"]: e["data"] for e in self._raw(cid, name, MOST_MB) if e.get("content")}
            pairs = moves(real, gone, fresh, moved, lambda p: not twin(p) and look(real, p)) if gone and fresh else []
            parts = sum(len(files) for *_, files in pairs) + sum(e["kind"] == "folder" and e["path"] in found and was_folder(real, e["path"], old, to) for old, to, folder, _ in pairs if folder for e in entries)
        self.compared[cid, name] = compared
        old = [p for p in base if p not in found]
        for p in old:
            del base[p]
        if new or old:
            self.box.store.set_base(cid, name, base)
        return len(found) - parts  # what was renamed is one change

    def commits(self, cid, folder):
        """Did the model change a git history, such as with a commit, a stash or a tag? That never reaches the real folder."""
        return any(re.search(r"(^|/)\.git/(modules/.+/)?(HEAD|packed-refs|refs/(?!remotes/).+)$", e["path"], re.I) and e["kind"] in ("file", "gone") for e in self._raw(cid, folder["name"]))

    def _missing(self, real, fresh, paths, windows, most=1000):
        """In folders that the model deleted and made again, what isn't in the layer counts as deleted. fresh: those folders."""
        out, todo, looked = [], list(fresh), 0
        while todo and len(out) < most and looked < 5000:
            path, looked = todo.pop(), looked + 1
            for other in self._names(real, path):
                one = path + "/" + other
                if in_git(one, windows):
                    continue
                if one not in paths:
                    out.append(one)
                elif paths[one] == "folder" and one not in fresh and (look(real, one) or [0])[0] == "folder":
                    todo.append(one)
        return out

    def snapshot(self, cid, folder):
        """Freeze what the model changed, so that what you approve is exactly what you saw."""
        name, folder = folder["name"], dict(folder, chat=cid)
        self.note(cid, folder)
        base, windows = self.box.store.base(cid, name), folder["kind"] == "windows"
        token = secrets.token_hex(8)
        where = self.box._dir(cid, "review", name)
        shutil.rmtree(where, ignore_errors=True)
        place = os.path.join(where, token)
        os.makedirs(place, mode=0o700)
        changes, git, cut, seen, room = [], 0, False, set(), MOST_MB * 1048576

        def add(path, what, **more):
            now = None if what.startswith("new") and twin(path) else look(real, path, deep=what == "deleted")
            if visible(path) != path:
                more["shown"] = visible(path)
            home = next((f for f in fresh if path.startswith(f + "/")), None)
            if home:
                more["within"] = home
            problem = more.pop("problem", None) or bad_name(path, windows and what != "deleted")
            wall = next((b for b in blocked if path.startswith(b + "/")), None)
            if wall and not problem:
                problem = "The file %s is in the way. Delete it first." % visible(wall)
            changes.append(dict(more, id=len(changes), path=path, what=what, now=now, problem=problem,
                                conflict=not problem and path in base and base[path] != now))
            return len(changes) - 1

        def deleted(path):
            info = look(real, path)
            if info:
                files, history = 1, False
                if info[0] == "folder":
                    with contextlib.suppress(OSError):
                        _, files, history = contents(real, path)
                add(path, "deleted", folder=info[0] == "folder", size=info[1], files=files, history=history)
        with self._real(folder) as real:
            entries = self._raw(cid, name, MOST_MB)
            paths, data = {e["path"] for e in entries}, {}
            twin = twins([e["path"] for e in entries if e["kind"] == "gone" and not in_git(e["path"], windows)], windows)
            stamps, idle = {e["path"]: e["stamp"] for e in entries if e.get("stamp")}, []  # idle: in the layer, but no change
            # Folders that the model deleted and made again: what isn't in the layer there counts as deleted.
            fresh = [e["path"] for e in entries if e["kind"] == "folder" and e["fresh"] and (look(real, e["path"]) or [0])[0] == "folder"]
            blocked = [e["path"] for e in entries if e["kind"] == "folder" and not twin(e["path"]) and (look(real, e["path"]) or ["folder"])[0] != "folder"]  # where you have a file
            for e in entries:
                path, kind = e["path"], e["kind"]
                if kind == "more":
                    cut = True
                    continue
                if in_git(path, windows):
                    git += kind != "folder"
                    continue
                seen.add(path)
                now = None if kind != "gone" and twin(path) else look(real, path)
                if kind == "gone":
                    deleted(path)
                    if not now:
                        idle.append(path)
                elif kind == "folder":
                    if now and now[0] != "folder":
                        if not any(p.startswith(path + "/") and not in_git(p, windows) for p in paths):  # else what is in it says so, and can be taken back one by one
                            add(path, "new folder", problem="A file with this name is in the way. Delete it first.")
                    elif not now and not any(p.startswith(path + "/") for p in paths):
                        add(path, "new folder")
                    if now and now[0] == "folder" and not any(path == f or path.startswith(f + "/") for f in fresh):
                        idle.append(path)
                elif kind == "file":
                    if now and now[0] == "folder":
                        add(path, "new", size=e["size"], problem="A folder with this name is in the way. Delete it first.")
                        continue
                    if e.get("left_out"):
                        add(path, "changed" if now else "new", size=e["size"], mode=e["mode"], large=True, problem=bad_name(path, windows) or "Too large to review here (%d MB)." % (e["size"] // 1048576))
                        continue
                    old, more = None, {}
                    if e["mode"] & 0o111 and not windows and not (now and self._runs(real, path)):
                        more["runs"] = True
                    if now and now[0] == "file":
                        with contextlib.suppress(OSError):
                            if now[1] == e["size"] and not more and read(real, path, now[1]) == e["data"]:
                                if not any(path.startswith(f + "/") for f in fresh):  # there, a missing file would mean a deleted one
                                    idle.append(path)
                                continue  # the same as the real file
                        if PICTURE.search(path) and now[1] <= min(MOST_PICTURE, room):
                            with contextlib.suppress(OSError):
                                old = read(real, path, MOST_PICTURE)
                        elif now[1] > min(MOST_TEXT, room):
                            more["no_diff"] = "Your version is %d MB, too large to show the difference." % max(1, now[1] >> 20)
                        else:
                            with contextlib.suppress(OSError):
                                old = read(real, path, MOST_TEXT)
                    n = add(path, "changed" if now else "new", size=e["size"], mode=e["mode"], binary=b"\0" in e["data"][:8192] or b"\0" in (old or b"")[:8192], **more)
                    self._keep(place, "%d.new" % n, e["data"])
                    data[path] = e["data"]
                    if PICTURE.search(path) and changes[n]["binary"]:
                        changes[n]["picture"] = True
                    if old is not None and (not changes[n]["binary"] or changes[n].get("picture")):
                        room -= len(old)
                        self._keep(place, "%d.old" % n, old)
                elif kind == "link":
                    to = e["to"]
                    if now and now[0] == "link":
                        with contextlib.suppress(OSError), parent(real, path) as (fd, last):
                            if os.readlink(last, dir_fd=fd) == to:
                                continue
                    leads = os.path.normpath(os.path.join(os.path.dirname(path), to))
                    steps = [p for p in to.split("/") if p not in ("", ".")]
                    down = next((n for n, p in enumerate(steps) if p != ".."), len(steps))
                    problem = "Links can't be made in a Windows folder." if windows else \
                        "This link leads out of the folder." if os.path.isabs(to) or leads == ".." or leads.startswith("../") else \
                        "This link goes up again after going down, so where it leads can change." if ".." in steps[down:] else \
                        "A folder with this name is in the way. Delete it first." if now and now[0] == "folder" else None
                    add(path, "link", to=to, problem=problem)
                else:
                    add(path, "new", problem="This isn't an ordinary file.")
            for path in self._missing(real, fresh, {e["path"]: e["kind"] for e in entries}, windows, 20000) if not cut else ():  # else it may only be missing in the list
                deleted(path)
            made = [e["path"] for e in entries if e["kind"] == "folder" and e["fresh"] and e["path"] not in fresh]  # where there was something else before
            self._join(real, changes, data, twin, windows, "/run/qubane/%s/shared/%s" % (cid, name))
        result = {"token": token, "name": name, "path": folder["path"], "git": git, "cut": cut, "changes": changes, "made": made}
        self._keep(place, "list.json", json.dumps(result).encode())
        self._keep(place, "stamps.json", json.dumps([stamps, sorted(idle, reverse=True)]).encode())
        return result

    @staticmethod
    def _join(real, changes, data, twin, windows, layer):
        """What the model only renamed or moved is one change, "renamed". The deleted and the new files it consists of stay in
        the list with "part": they aren't shown, and are dropped with it. Else you could apply one without the other."""
        gone = {c["path"]: c for c in changes if c["what"] == "deleted" and not c["problem"] and not c.get("within")}
        # Also those too large to be shown: to rename the real file, its new contents aren't needed, only compared.
        new = {c["path"]: c for c in changes if c["what"] == "new" and c["now"] is None and not c.get("within") and (not c["problem"] or c.get("large")) and not bad_name(c["path"], windows)}
        stuck = {c["path"]: c for c in changes if c["what"] == "new" and c["problem"] and "size" in c}
        if not gone or not new and not stuck:
            return

        def same(old, to):
            with contextlib.suppress(OSError):
                c = new[to]
                if c.get("runs") or c.get("large") and c["mode"] & 0o111 and not windows:
                    if not Reviews._runs(real, old):
                        return False
                if to in data:
                    return read(real, old, len(data[to])) == data[to]
                if os.path.ismount(layer):
                    return alike_in(layer, real, old, to)
            return False
        for old, to, folder, files in moves(real, gone, {p: c["size"] for p, c in new.items()}, same, lambda p: not twin(p) and look(real, p)):
            parts = [gone.pop(old)] + [new.pop(p) for p in files]
            if folder:  # and the empty folders in it
                parts += [c for c in changes if c["what"] == "new folder" and not c["problem"] and was_folder(real, c["path"], old, to)]
            more = {"shown": visible(to), "shown_from": visible(old)} if visible(to + old) != to + old else {}
            joined = dict(more, id=len(changes), path=to, what="renamed", now=look(real, to), was=look(real, old, deep=True), problem=None, conflict=False, folder=folder, files=len(files), binary=True,
                          picture=bool(not folder and parts[1].get("picture")), parts=[c["id"] for c in parts], size=parts[1]["size"], **{"from": old})
            for c in parts:
                c["part"] = joined["id"]
            changes.append(joined)
        # A folder of which only some files are elsewhere now. Applying one without the other would lose them.
        for c in gone.values():
            inner = files_in(real, c["path"]) if c["folder"] else None
            if inner:
                c["moved"] = sum(any(new[t]["size"] == size and same(c["path"] + "/" + p, t) for t in new) for p, size in inner.items() if size)
            # What can't be applied may be all that is left of it, so the real one stays.
            sizes = {s["size"] for p, s in stuck.items() if "part" not in s and s["size"]}
            if sizes and (inner is None and c["folder"] or sizes & set((inner or {}).values()) or c["size"] in sizes):
                c["problem"] = "It isn't deleted from here, because what was in it may now be in a file that can't be applied."

    @staticmethod
    def _keep(place, name, data):
        with open(os.open(os.path.join(place, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(data)

    @staticmethod
    def _names(real, path):
        with contextlib.suppress(OSError):
            fd = inside(real, path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                return sorted(os.listdir(fd))
            finally:
                os.close(fd)
        return []

    @staticmethod
    def _runs(real, path):
        with contextlib.suppress(OSError), parent(real, path) as (fd, name):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            return stat.S_ISREG(info.st_mode) and bool(info.st_mode & 0o111)
        return False

    def _load(self, cid, name, token):
        if not re.fullmatch(r"[0-9a-f]{16}", str(token)):
            raise ValueError("That review isn't open any more.")
        place = self.box._dir(cid, "review", name, token)
        try:
            with open(os.path.join(place, "list.json"), encoding="utf-8") as f:
                return place, json.load(f)
        except OSError:
            raise ValueError("That review isn't open any more. Open it again.")

    def stamps(self, cid, name, token):
        """What the layer was like when the review was opened: ({path: stamp}, [paths that are no change])."""
        try:
            with open(os.path.join(self._load(cid, name, token)[0], "stamps.json"), encoding="utf-8") as f:
                return tuple(json.load(f))
        except OSError:
            raise ValueError("That review isn't open any more. Open it again.")

    def difference(self, cid, name, token, n):
        """One change as text: {"diff": lines} or {"note": why there is none}."""
        place, listed = self._load(cid, name, token)
        change = listed["changes"][n]
        old, new = os.path.join(place, "%d.old" % n), os.path.join(place, "%d.new" % n)
        if change["what"] == "renamed":
            note = "The folder with everything in it: %d %s. Nothing in the files changes." % (change["files"], "file" if change["files"] == 1 else "files") if change["folder"] else "Only the name changes, or the place. What's in the file stays the same."
            return {"note": note, **({"pictures": ["new"], "name": change["path"]} if change["picture"] else {})}
        if change.get("picture"):
            return {"pictures": [k for k, f in (("old", old), ("new", new)) if os.path.exists(f)], "name": change["path"]}
        if change.get("to"):
            return {"note": "A link to " + visible(change["to"])}
        if change["what"] == "deleted":
            if change["folder"]:
                return {"note": "The folder and everything in it: %d %s." % (change["files"], "file" if change["files"] == 1 else "files")}
            folder = dict(next(f for f in self.box.store.folders(cid) if f["name"] == name), chat=cid)
            with self._real(folder) as real:
                if change["now"][0] == "link":
                    with parent(real, change["path"]) as (fd, last):
                        return {"note": "A link to " + visible(os.readlink(last, dir_fd=fd))}
                if change["now"][0] != "file":
                    return {"note": "This isn't an ordinary file."}
                data = read(real, change["path"], SHOWN)
            if PICTURE.search(change["path"]) and b"\0" in data and change["size"] <= MOST_PICTURE:
                return {"pictures": ["old"], "name": change["path"]}
            return {"note": "Not a text file."} if b"\0" in data else {"diff": "".join("-%s\n" % visible(line.removesuffix("\r")) for line in data.decode("utf-8", "replace").removesuffix("\n").split("\n"))[:SHOWN]}
        if not os.path.exists(new):
            return {"note": change["problem"] or "Nothing to show."}
        if change["binary"]:
            return {"note": "Not a text file. It's %s now." % ("{:,} bytes".format(change["size"]))}
        if change.get("no_diff"):
            return {"note": change["no_diff"]}
        r = subprocess.run(["diff", "-a", "-U4", "--", old if os.path.exists(old) else "/dev/null", new], capture_output=True, timeout=60)
        text = r.stdout.decode("utf-8", "replace").split("\n", 2)[-1] if r.stdout else ""
        ends = [None, None]
        for n_, file in enumerate((old, new)):
            with contextlib.suppress(OSError), open(file, "rb") as f:
                ends[n_] = b"\r\n" in f.read(1 << 20)
        text = "\n".join(visible(line.removesuffix("\r")) for line in text.split("\n"))
        if None not in ends and ends[0] != ends[1]:
            text = "@@ The line ends change from %s @@\n" % ("Windows style to Linux style" if ends[0] else "Linux style to Windows style") + text
        return {"diff": text[:SHOWN], "cut": len(text) > SHOWN} if text else {"note": "Its contents stay the same. It becomes a program that can be run." if change.get("runs") and change["what"] == "changed" else "The file is empty."}

    def picture(self, cid, name, token, n, which):
        """The bytes of a picture, before or after the model changed it."""
        place, listed = self._load(cid, name, token)
        change = listed["changes"][n]
        if change["what"] == "deleted" and which == "old":
            folder = dict(next(f for f in self.box.store.folders(cid) if f["name"] == name), chat=cid)
            with self._real(folder) as real:
                if not PICTURE.search(change["path"]) or look(real, change["path"], deep=True) != change["now"]:
                    raise ValueError("It was changed after you opened this review.")
                return read(real, change["path"], MOST_PICTURE)
        if not change.get("picture"):
            raise ValueError("That isn't a picture.")
        at = os.path.join(place, "%d.%s" % (change["parts"][1] if change["what"] == "renamed" else n, which))
        try:
            with open(at, "rb") as f:
                return f.read()
        except OSError:
            raise ValueError("That review isn't open any more. Open it again.")

    @staticmethod
    def whole(changes, ids):
        """The chosen changes. A part of a renamed file or folder can't be chosen alone."""
        chosen = [changes[n] for n in ids]
        if any("part" in c for c in chosen):
            raise ValueError("That belongs to a renamed file.")
        return chosen

    def apply(self, cid, folder, token, ids):
        """Write the chosen changes to the real folder. Returns {id: None or what went wrong}."""
        name, folder = folder["name"], dict(folder, chat=cid)
        place, listed = self._load(cid, name, token)
        results = {}
        with self._real(folder, write=True) as real:
            chosen = self.whole(listed["changes"], ids)
            # Deleted first is only what is in the way of something else, and the rest at the end, when everything new is safely
            # there. Renamed folders come before what goes into them.
            others = [c["path"] for c in chosen if c["what"] != "deleted"]
            blocks = {c["id"] for c in chosen if c["what"] == "deleted" and any(p == c["path"] or p.startswith(c["path"] + "/") or c["path"].startswith(p + "/") for p in others)}
            lost = False
            for c in sorted(chosen, key=lambda c: (0 if c["id"] in blocks else 3 if c["what"] == "deleted" else 1 if c["what"] == "renamed" else 2, not c.get("folder"), c["path"])):
                try:
                    if lost and c["what"] == "deleted" and not c["problem"]:
                        raise OSError("Not deleted, because something new couldn't be written.")
                    if c["problem"]:
                        raise OSError(c["problem"])
                    if look(real, c["path"], deep=c["what"] == "deleted") != c["now"] or c["what"] == "renamed" and look(real, c["from"], deep=True) != c["was"]:
                        raise OSError("It was changed after you opened this review. Look at it again.")
                    self._write(real, c, place)
                    results[c["id"]] = None
                except OSError as e:
                    lost = lost or c["what"] == "new" and not c["problem"]
                    results[c["id"]] = e.strerror or str(e)
        return results

    @staticmethod
    def _write(real, c, place):
        if c["what"] == "renamed":  # the real one moves, so it keeps its date and all else
            with parent(real, c["from"]) as (old, was), parent(real, c["path"], make=True) as (new, name):
                os.rename(was, name, src_dir_fd=old, dst_dir_fd=new)
            return
        with parent(real, c["path"], make=c["what"] != "deleted") as (fd, name):
            if c["what"] == "deleted":
                if c["folder"]:
                    shutil.rmtree(name, dir_fd=fd)
                else:
                    os.unlink(name, dir_fd=fd)
                return
            if c["what"] == "new folder":
                os.mkdir(name, 0o755, dir_fd=fd)
                return
            new = ".qubane-%s.tmp" % secrets.token_hex(4)
            try:
                if c["what"] == "link":
                    os.symlink(c["to"], new, dir_fd=fd)
                else:
                    mode = 0o755 if c["mode"] & 0o100 else 0o644
                    with contextlib.suppress(OSError):
                        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        if stat.S_ISREG(info.st_mode):  # a link's own mode means nothing
                            mode = stat.S_IMODE(info.st_mode) & 0o777 | c["mode"] & 0o111
                    with open(os.path.join(place, "%d.new" % c["id"]), "rb") as source, \
                            open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd), "wb") as target:
                        shutil.copyfileobj(source, target)
                        target.flush()
                        os.fsync(target.fileno())
                        with contextlib.suppress(OSError):
                            os.fchmod(target.fileno(), mode)
                os.replace(new, name, src_dir_fd=fd, dst_dir_fd=fd)
            except OSError:
                with contextlib.suppress(OSError):
                    os.unlink(new, dir_fd=fd)
                raise
