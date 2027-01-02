"""Small programs that run inside the container, always with the image's own Python (/usr/bin/python3 -I)."""

# Every command runs under a small shell that stays until the command ends, so it can always be found again.
KEEP = '"$@"; exit $?'

# Stops one command and everything it started: processes with its mark in their environment, and all their children,
# whose environment may be different. With "running" as the second word it first looks whether the command still runs.
# If not, what it left in the background is left alone.
STOP_RUN = r"""
import os, signal, sys, time
mark = ("QUBANE_RUN=" + sys.argv[1]).encode()
def look():
    parents, marked = {}, set()
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            state, parent = open("/proc/%s/stat" % pid, "rb").read().rsplit(b")", 1)[1].split()[:2]
            if state == b"Z": continue
            parents[int(pid)] = int(parent)
            if mark in open("/proc/%s/environ" % pid, "rb").read().split(b"\0"): marked.add(int(pid))
        except OSError:
            pass
    return parents, marked
parents, marked = look()
if sys.argv[2:] == ["running"] and not any(parents[p] == 0 for p in marked):  # 0: started from outside
    print("already finished")
    sys.exit()
found = set()
for attempt in range(50):  # hold them all still first, so none can start another one unseen
    parents, marked = look()
    group, size = found | marked, -1
    while size != len(group):
        size = len(group)
        group |= {p for p, parent in parents.items() if parent in group}
    group &= set(parents)
    if group <= found: break
    for pid in group - found:
        try: os.kill(pid, signal.SIGSTOP)
        except OSError: pass
    found |= group
for pid in found:
    try: os.kill(pid, signal.SIGKILL)
    except OSError: pass
"""

# The marks of commands that were started from outside, before a moment in seconds since the PC started, and still run.
RUNNING = r"""
import os, sys
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        state, parent, *more = open("/proc/%s/stat" % pid, "rb").read().rsplit(b")", 1)[1].split()
        if parent == b"0" and state != b"Z" and int(more[17]) / os.sysconf("SC_CLK_TCK") < float(sys.argv[1]): print(*(e[11:].decode() for e in open("/proc/%s/environ" % pid, "rb").read().split(b"\0") if e.startswith(b"QUBANE_RUN=")))
    except OSError: pass
"""

# Stops the processes that have a shared folder open, and prints their names.
RELEASE = r"""
import os, signal, sys, time
top = sys.argv[1]
def users():
    out = {}
    for pid in filter(str.isdigit, os.listdir("/proc")):
        if int(pid) in (1, os.getpid()): continue
        base, seen = "/proc/" + pid, []
        for link in ("cwd", "root", "exe"):
            try: seen.append(os.readlink(base + "/" + link))
            except OSError: pass
        try: seen += [os.readlink(base + "/fd/" + fd) for fd in os.listdir(base + "/fd")]
        except OSError: pass
        try: seen += [l.split(None, 5)[5].strip() for l in open(base + "/maps", errors="replace") if len(l.split(None, 5)) > 5]
        except OSError: pass
        if any(p == top or p.startswith(top + "/") for p in seen):
            try: out[int(pid)] = open(base + "/comm", errors="replace").read().strip()
            except OSError: pass
    return out
names = set()
for sig, wait in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 1.0)):
    end = time.time() + wait
    for pid, name in users().items():
        names.add(name)
        try: os.kill(pid, sig)
        except OSError: pass
    while time.time() < end and users(): time.sleep(0.05)
print("\n".join(sorted(names)))
"""

# Lets Python in a subagent's container find what pip installed for the chat, after its own packages.
SEE_PACKAGES = """import os, site, sys
there = "%s/.local/lib/python%d.%d/site-packages" % (sys.argv[1], *sys.version_info[:2])
here = os.path.expanduser("~/.local/lib/python%d.%d/site-packages" % sys.version_info[:2])
os.makedirs(here, exist_ok=True)
open(os.path.join(here, "of-the-chat.pth"), "w").write("import os, site; os.path.isdir(%r) and site.addsitedir(%r)\\n" % (there, there))
"""

# Where the files and folders are that were picked for a subagent. A link is followed here, but not those inside a folder.
FIND = r"""
import json, os, sys
areas, found = ("/workspace", "/archive", "/shared", "/skills", "/home/agent", "/tmp"), []
for given in sys.argv[1:]:
    path = os.path.realpath(os.path.join("/workspace", os.path.expanduser(given)))
    if not os.path.exists(path):
        sys.exit("There is no %s." % given)
    if not any(path == a or path.startswith(a + "/") for a in areas):
        sys.exit("%s isn't one of your files." % given)
    if not os.access(path, os.R_OK | (os.X_OK if os.path.isdir(path) else 0)):
        sys.exit("%s can't be read." % given)
    found.append(path)
print(json.dumps([p for p in dict.fromkeys(found) if not any(p.startswith(o + "/") for o in found)]))
"""

# Reads a file, up to a limit. The first line of output is the whole file's size.
READ = r"""
import os, stat, sys
path, limit = sys.argv[1], int(sys.argv[2])
try:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        sys.exit("%s is not a file" % path)
    out = sys.stdout.buffer
    out.write(b"%d\n" % info.st_size)
    while limit > 0:
        data = os.read(fd, min(limit, 1 << 20))
        if not data: break
        out.write(data); limit -= len(data)
    out.flush()
except OSError as e:
    sys.exit("%s: %s" % (path, e.strerror))
"""

# Some lines of a file of any size, as JSON: [lines, how many there are or null when it goes on].
READ_LINES = r"""
import json, os, stat, sys
path, first, count = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
try:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode): sys.exit("%s is not a file" % path)
    out, n, size, more = [], 0, 0, False
    with open(fd, "rb") as f:
        while True:
            line = f.readline(1 << 20)
            if not line: break
            whole = line.endswith(b"\n")
            rest = 0
            while not whole:
                part = f.readline(1 << 20)
                if not part: break
                rest += len(part); whole = part.endswith(b"\n")
            if n == 0 and b"\0" in line[:8192]: sys.exit("%s isn't a text file. Look at it with the shell, for example with file or xxd." % path)
            n += 1
            if n < first: continue
            if len(out) >= count or size > 200000: more = True; break
            text = line.rstrip(b"\r\n").decode("utf-8", "replace")
            if len(text) > 2000: rest += len(text) - 2000; text = text[:2000]
            if rest: text += "[... %d more characters]" % rest
            out.append(text); size += len(text)
    print(json.dumps([out, None if more else n]))
except OSError as e:
    sys.exit("%s: %s" % (path, e.strerror))
"""

# A folder's files as JSON: {path: [contents, can it be run]}. Links are left out.
READ_FOLDER = r"""
import base64, json, os, stat, sys
top, left, out = sys.argv[1], int(sys.argv[2]), {}
if not os.path.isdir(top):
    sys.exit("%s is not a folder" % top)
for where, folders, names in os.walk(top):
    folders[:] = [f for f in folders if f not in (".git", "__pycache__", "node_modules")]
    for name in names:
        path = os.path.join(where, name)
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            continue
        left -= info.st_size
        if left < 0 or len(out) >= 500:
            sys.exit("%s is too large: up to %s MB and 500 files" % (top, int(sys.argv[2]) >> 20))
        with open(path, "rb") as f:
            out[os.path.relpath(path, top)] = [base64.b64encode(f.read(info.st_size)).decode(), bool(info.st_mode & 0o111)]
json.dump(out, sys.stdout)
"""

# Replaces a file in one step, so the old one stays whole when anything goes wrong.
WRITE = r"""
import os, stat, sys
path, size = sys.argv[1], int(sys.argv[2])
new = None
try:
    path = os.path.realpath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        old = os.stat(path)
        if not stat.S_ISREG(old.st_mode):
            sys.exit("%s is not a file" % path)
        mode = stat.S_IMODE(old.st_mode)
    except FileNotFoundError:
        mode = 0o644
    name = os.path.join(os.path.dirname(path), ".qubane-%d.tmp" % os.getpid())
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    new = name
    with os.fdopen(fd, "wb") as f:
        while True:
            data = sys.stdin.buffer.read(1 << 20)
            if not data: break
            f.write(data)
        f.flush(); os.fsync(f.fileno())
        if f.tell() != size:
            sys.exit("%s: the data did not arrive completely" % path)
    try: os.chmod(new, mode)
    except OSError: pass  # Windows folders have no such permissions
    os.replace(new, path); new = None
except OSError as e:
    sys.exit("%s: %s" % (path, e.strerror))
finally:
    if new:
        try: os.unlink(new)
        except OSError: pass
"""

# Fetches a web page and turns it into text. The first line of output is JSON about it.
FETCH = r"""
import html.parser, http.client, json, re, signal, sys, urllib.error, urllib.parse, urllib.request, zlib
url = sys.argv[1]
LIMIT = 5 * 1024 * 1024
def late(*_): raise TimeoutError("it took too long")
signal.signal(signal.SIGALRM, late); signal.alarm(45)  # some pages never end
class Page(html.parser.HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg", "nav", "footer", "iframe", "button", "select"}
    BLOCK = {"p", "div", "section", "article", "main", "header", "aside", "ul", "ol", "table", "blockquote", "figure", "dl", "dt", "dd", "details", "summary"}
    def __init__(self, base):
        super().__init__(); self.base, self.out, self.skip, self.pre, self.link, self.lists, self.title, self.in_title = base, [], 0, 0, None, [], "", False
    def put(self, text): self.out.append(text)
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in self.SKIP: self.skip += 1
        if self.skip: return
        if tag == "title": self.in_title = True
        elif re.fullmatch("h[1-6]", tag): self.put("\n\n" + "#" * int(tag[1]) + " ")
        elif tag == "br": self.put("\n")
        elif tag == "hr": self.put("\n\n---\n\n")
        elif tag == "pre": self.pre += 1; self.put("\n\n```\n")
        elif tag == "code" and not self.pre: self.put("`")
        elif tag in ("b", "strong"): self.put("**")
        elif tag == "a": self.link = (len(self.out), a.get("href") or "")
        elif tag == "img" and a.get("alt"): self.put("[image: %s]" % a["alt"])
        elif tag == "li": self.put("\n" + "  " * max(0, len(self.lists) - 1) + ("- " if not self.lists or self.lists[-1] is None else "%d. " % self.lists[-1]))
        elif tag == "tr": self.put("\n")
        elif tag in ("td", "th"): self.put(" | ")
        if tag in ("ul", "ol"): self.lists.append(1 if tag == "ol" else None)
        if tag in self.BLOCK and tag not in ("ul", "ol") or tag in ("ul", "ol") and len(self.lists) == 1: self.put("\n\n")
    def handle_endtag(self, tag):
        if tag in self.SKIP: self.skip = max(0, self.skip - 1); return
        if self.skip: return
        if tag == "title": self.in_title = False
        elif tag == "pre" and self.pre: self.pre -= 1; self.put("\n```\n\n")
        elif tag == "code" and not self.pre: self.put("`")
        elif tag in ("b", "strong"): self.put("**")
        elif tag == "a" and self.link:
            at, href = self.link; self.link = None
            text = "".join(self.out[at:]).strip()
            if text and href and not href.startswith(("#", "javascript:")):
                self.out[at:] = ["[%s](%s)" % (re.sub(r"\s+", " ", text), urllib.parse.urljoin(self.base, href))]
        elif tag == "li" and self.lists and self.lists[-1] is not None: self.lists[-1] += 1
        elif tag in ("ul", "ol") and self.lists: self.lists.pop(); self.put("\n")
        elif tag in self.BLOCK or re.fullmatch("h[1-6]", tag): self.put("\n\n")
    def handle_data(self, data):
        if self.in_title: self.title += data
        elif not self.skip: self.put(data if self.pre else re.sub(r"\s+", " ", data))
def unpack(data, kind):
    out = b""
    while data and len(out) < LIMIT * 4:  # gzip may have several parts
        part = zlib.decompressobj(kind)
        try: out += part.decompress(data, LIMIT * 4 - len(out))
        except zlib.error:
            if out: break  # only something after the end
            raise
        data = part.unused_data
    return out
def fail(text):
    print(json.dumps({"error": text})); sys.exit()
try:
    parts = urllib.parse.urlsplit(url.replace(" ", "%20"))  # letters such as ü are allowed in addresses, but not sent as they are
    place = (parts.hostname or "").encode("idna").decode()
    place = ("[%s]" % place if ":" in place else place) + (":%d" % parts.port if parts.port else "")
    known = "%/:=&?~+!$,;'@()*[]"
    url = urllib.parse.urlunsplit((parts.scheme, place, urllib.parse.quote(parts.path, known), urllib.parse.quote(parts.query, known), ""))
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; Qubane; personal assistant)", "Accept": "text/html,text/plain,application/json,*/*;q=0.5",
                                                   "Accept-Language": "en,*;q=0.5", "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(request, timeout=30) as r:
        data, size, missing = bytearray(), r.length, ""
        kind, final, charset = r.headers.get_content_type(), r.geturl(), r.headers.get_content_charset()
        try:
            while len(data) <= LIMIT and len(data) != size and (part := r.read1(65536)): data += part
            if size and len(data) < min(size, LIMIT): missing = "The connection broke off, so the rest of the page is missing."
        except (OSError, http.client.HTTPException) as e:
            if not data: raise
            missing = "The page didn't end, so this is only what came in the first 45 seconds." if str(e) == "it took too long" else "The connection broke off, so the rest of the page is missing."
        signal.alarm(0)
        data, packed = bytes(data), (r.headers.get("Content-Encoding") or "").strip().lower()
        if packed in ("gzip", "x-gzip"): data = unpack(data, 31)
        elif packed == "deflate":  # some leave out its two first bytes
            try: data = unpack(data, 15)
            except zlib.error: data = unpack(data, -15)
        elif packed in ("br", "zstd", "compress"): fail("The site sent this page packed in a way that can't be read here (%s). Try another source." % packed)
except urllib.error.HTTPError as e:
    fail("The site answered with status %d (%s). It may block programs, or the page may not exist. Try another source." % (e.code, e.reason))
except Exception as e:
    fail("The page could not be fetched: %s" % (getattr(e, "reason", None) or e))
cut = len(data) > LIMIT
if b"\0" in data[:4096] or not (kind.startswith("text/") or re.search("json|xml|javascript|yaml", kind)):
    fail("This is not a text page (%s). Download it with the shell instead." % kind)
if not charset:
    found = re.search(rb"charset=[\"']?([\w-]+)", data[:4096]); charset = found.group(1).decode() if found else "utf-8"
try: text = data.decode(charset, "replace")
except LookupError: text = data.decode("utf-8", "replace")
title, thin = "", False
if kind in ("text/html", "application/xhtml+xml"):
    page = Page(final); page.feed(text); page.close(); title = re.sub(r"\s+", " ", page.title).strip()
    text = re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+\n", "\n", "".join(page.out))).strip()
    thin = len(text) < 200
print(json.dumps({"url": final, "title": title, "cut": cut, "thin": thin, "missing": missing}))
sys.stdout.write(text)
"""

# Passes connections on to ports in the container. Each message is a number, a kind (0 open, 1 data, 2 end, 3 opened or not) and a length.
# 4 (wait) and 5 (go on) hold up whoever sends in one connection, in both directions.
RELAY = r"""
import asyncio, struct, sys
async def main():
    loop = asyncio.get_running_loop()
    come = asyncio.StreamReader(limit=1 << 22)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(come), sys.stdin.buffer)
    transport, protocol = await loop.connect_write_pipe(asyncio.streams.FlowControlMixin, sys.stdout.buffer)
    go = asyncio.StreamWriter(transport, protocol, None, loop)
    conns, tasks, gates = {}, set(), {}
    async def send(n, kind, data=b""):
        go.write(struct.pack(">IBI", n, kind, len(data)) + data)
        await go.drain()
    async def one(n, port):
        for host in ("127.0.0.1", "::1"):
            try: r, w = await asyncio.wait_for(asyncio.open_connection(host, port), 5)
            except (OSError, asyncio.TimeoutError): continue
            break
        else: return await send(n, 3, b"\0")
        conns[n] = [asyncio.Queue(), 0, False]  # what goes to the program, how much that is, and whether Qubane was told to wait
        writer = asyncio.create_task(give(n, w, conns[n]))
        tasks.add(writer)
        writer.add_done_callback(tasks.discard)
        gates[n] = gate = asyncio.Event()
        gate.set()
        await send(n, 3, b"\1")
        try:
            while data := await r.read(65536):
                await send(n, 1, data)
                await gate.wait()
        except OSError: pass
        gates.pop(n, None)
        conns.pop(n, None)
        await send(n, 2)
        writer.cancel()
        w.close()
    async def give(n, w, conn):  # what goes to the program. Each has its own queue, so one that doesn't read holds up nobody else
        try:
            while (data := await conn[0].get()) is not None:
                w.write(data)
                await w.drain()
                conn[1] -= len(data)
                if conn[2] and conn[1] < 1 << 20 and n in conns: conn[2] = False; await send(n, 5)
        except OSError: pass
        w.close()
    while True:
        try: n, kind, size = struct.unpack(">IBI", await come.readexactly(9)); data = await come.readexactly(size)
        except asyncio.IncompleteReadError: return
        if kind == 0: t = asyncio.create_task(one(n, struct.unpack(">H", data)[0])); tasks.add(t); t.add_done_callback(tasks.discard)
        elif n in conns:
            conn = conns[n]
            try:
                if kind == 1:
                    conn[0].put_nowait(data)
                    conn[1] += len(data)
                    if conn[1] > 8 << 20 and not conn[2]: conn[2] = True; await send(n, 4)  # the program is slow: the rest of the upload waits outside
                elif kind == 4: n in gates and gates[n].clear()  # the reader is slow: wait for it
                elif kind == 5: n in gates and gates[n].set()
                else: conns.pop(n); conn[0].put_nowait(None); n in gates and gates[n].set()
            except OSError: pass
asyncio.run(main())
"""

# What a subagent made, from the lists of its files before and now. "made" gets the names of what goes back, and "next" is what the list
# is after that. The deleted ones are null when there is no list from before. Files that it can't read itself aren't in either, so they count as new once it can. Folders that it can't look into have a / at the end.
MADE = r"""
import json, os
at, listed = "/tmp/.qubane-", "/home/agent/.qubane-listed"  # its workspace, with its home folder, can be full
def read(path):
    with open(path, "rb") as f: return f.read().split(b"\0")[:-1]
def write(name, lines):
    with open(at + name, "wb") as f: f.write(b"".join(line + b"\0" for line in lines))
def shut(path, how): return os.path.lexists(path) and not os.path.islink(path) and not os.access(path, how)
known = next((path for path in (listed, at + "before") if os.path.exists(path)), None)
before, now, closed = set(read(known) if known else ()), read(at + "now"), set()
for folder, dirs, files in os.walk(b"."):
    closed.update(os.path.join(folder, d) + b"/" for d in dirs if shut(os.path.join(folder, d), os.R_OK | os.X_OK))
    closed.update(os.path.join(folder, f) for f in files if shut(os.path.join(folder, f), os.R_OK))
name = lambda line: line.split(b" ", 4)[4]
left = [line for line in now if name(line) not in closed]
made = [name(line) for line in left if line not in before]
write("made", made)
write("next", left)
hidden = tuple(c for c in closed if c.endswith(b"/"))
gone = [n for n in {name(line) for line in before} - {name(line) for line in now} if not n.startswith(hidden)]
print(json.dumps([len(made)] + [([n[2:].decode("utf-8", "replace") for n in sorted(names)[:20]], len(names)) if names is not None else None for names in (gone if known else None, closed)]))
"""
