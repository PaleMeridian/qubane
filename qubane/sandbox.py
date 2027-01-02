"""The sandbox core: containers, disks, shared folders and running things inside them.

Everything the model does goes through run(), read_file(), write_file() and install_packages(), which
act inside the container. Nothing here opens a chat's files from outside, so a link planted in a
workspace can't lead to a file of yours.

All methods can be called from several threads and processes at once. They block, so call them
from a thread in an async program. Problems worth showing are raised as SandboxError.
"""

import base64
import codecs
import contextlib
import fcntl
import json
import logging
import os
import platform
import re
import secrets
import selectors
import shutil
import stat
import subprocess
import tempfile
import threading
import time

from . import inside, paths, places
from .review import Reviews, look
from .store import Store

log = logging.getLogger("qubane")
LEVELS = {"read": "ro", "review": "review", "write": "rw"}
BUSY = 16
GPU, GPU_FILES = "/dev/dxg", "/usr/lib/wsl"  # how WSL offers the PC's graphics card, and the driver's files for Linux programs
PARENT = "/home/parent"  # where a subagent finds the chat's home folder, with what was installed there by pip and npm
PROGRAMS = "/home/agent/.local/bin:/home/agent/.npm-global/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
CAPS = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "KILL", "SETGID", "SETUID")  # what installing packages needs
# The model can put programs in its home folder, which comes first in its own PATH. Qubane's own commands use this one.
SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
SECCOMP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "seccomp.json")
HUBS = "/run/qubane"
# Every file in a folder with what tells whether it's still the same, for "comm". Not whether it's newer than something: the clock can be set.
LISTED = r"(find . -ignore_readdir_race -type d ! \( -readable -executable \) -prune -o ! -type d -printf '%i %s %T@ %C@ %p\0' || exit 3) | LC_ALL=C sort -z"
# The same list for a subagent that 1.0.0 began: then there was a file from the moment it began, and the names of its files.
EARLIER = r"""set -o pipefail; rm -f /tmp/.qubane-before; [ -e /home/agent/.qubane-listed ] || [ ! -e /home/agent/.qubane-start ] || { %s &&
(find . ! -type d || true) | LC_ALL=C sort | LC_ALL=C comm -13 - /home/agent/.qubane-files | sed 's/^/0 0 0 0 /' | tr '\n' '\0'; } > /tmp/.qubane-before""" % LISTED.replace("-printf", "! -cnewer /home/agent/.qubane-start -printf")
BITS32 = platform.machine() == "x86_64"  # elsewhere there are none, or they are allowed anyway
SETUP = "4"  # raise this when containers have to be made differently: older ones are then replaced


# Is each of these packages installed, or one that stands for it, such as libasound2t64 for libasound2?
THERE = (r"""for p; do n="${p%:i386}"; dpkg -s -- "$p" >/dev/null 2>&1 || dpkg-query -W -f '${db:Status-Status}, ${Provides},\n' | grep '^installed' | """
         r"""grep -qF -e ", $n," -e ", $n (" || { echo "$p is not installed"; exit 1; }; done""")
BLOCKED32 = ("32-bit programs are blocked in this container. The user can allow them in the chat's information, at the top of the chat. "
             "Without that, qemu-i386 from the package qemu-user can run them, but slowly.")


def some(names, count):
    """Names of files for the model, quoted. They aren't all there when there are many."""
    return [json.dumps(n, ensure_ascii=False) for n in names] + (["%d more" % (count - len(names))] if count > len(names) else [])


def machine():
    """The memory in MB and the cores that this Linux has. On Windows, WSL gets a part of the PC's."""
    total = 8192
    with contextlib.suppress(OSError, ValueError, StopIteration), open("/proc/meminfo") as f:
        total = int(next(line for line in f if line.startswith("MemTotal:")).split()[1]) // 1024
    return total, os.cpu_count() or 1


def automatic():
    """What a chat gets on this PC without a setting."""
    total, cores = machine()
    return {"memory_gb": min(8, total * 3 / 4096), "cpus": min(4, cores), "agents_at_once": min(4, max(1, round(total / 2048)))}


def agents_at_once(settings):
    return settings.agents_at_once or automatic()["agents_at_once"]


def gpu_here():
    """Can containers use the graphics card? WSL has these when Windows has a driver for it."""
    return os.path.exists(GPU) and os.path.isdir(GPU_FILES + "/lib")


GONE = "%s isn't there any more: it was deleted, moved or renamed. So /shared/%s isn't there either. It comes back if the folder does."


def run_limited(args, stdin, timeout, most):
    """Like subprocess.run, but ends the program when it gives more than it should. Programs in a container run as the
    same user as the model's, so others there could write into their output and fill Qubane's memory."""
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    parts, over = {}, []

    def feed():
        with contextlib.suppress(OSError):
            proc.stdin.write(stdin)
        with contextlib.suppress(OSError):
            proc.stdin.close()

    def take(name, pipe, limit):
        got, size = [], 0
        while data := pipe.read1(1 << 18):
            size += len(data)
            if size > limit:
                over.append(name)
                proc.kill()
                break
            got.append(data)
        parts[name] = b"".join(got)
        pipe.close()
    threads = [threading.Thread(target=take, args=("out", proc.stdout, most), daemon=True), threading.Thread(target=take, args=("err", proc.stderr, 1 << 20), daemon=True)]
    threads += [threading.Thread(target=feed, daemon=True)] if stdin is not None else []
    for t in threads:
        t.start()
    try:
        proc.wait(timeout)
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    for t in threads:
        t.join(20)
    if over:
        raise SandboxError("Something in the container gave far more output than expected, so it was stopped.")
    return subprocess.CompletedProcess(args, proc.returncode, parts.get("out", b""), parts.get("err", b""))


class SandboxError(Exception):
    """A problem worded for the person using Qubane."""


class NeedsConfirmation(SandboxError):
    """Only the person can do this, after confirming. path: the real folder it's about."""

    def __init__(self, text, path=None):
        super().__init__(text)
        self.path = path


class Sandbox:
    def __init__(self, settings):
        self.counted = {}  # where Linux counts the memory of each running container
        self.settings = settings
        self.store = Store(settings.data)
        self.uid, self.gid = os.getuid(), os.getgid()
        self.checked = threading.local()
        self.reviews = Reviews(self)
        from .skills import Skills  # it needs the errors of this file
        self.skills = Skills(self)
        from .images import Images
        self.images = Images(self)
        self.browsers = None  # set by Browsers: they use the containers' network
        os.makedirs(os.path.join(settings.data, "locks"), exist_ok=True)

    # ---------------------------------------------------------------- small helpers

    def _docker(self, *args, check=True, stdin=None, timeout=180, most=16 << 20):
        try:
            r = run_limited(["docker", *args], stdin, timeout, most)
        except FileNotFoundError:
            raise SandboxError("Docker isn't installed in this WSL distro.")
        except subprocess.TimeoutExpired:
            raise SandboxError("Docker didn't answer in time (docker %s)." % args[0])
        except (OSError, ValueError) as e:
            raise SandboxError("Docker could not be asked (docker %s): %s" % (args[0], e))
        if check and r.returncode:
            raise SandboxError("Docker: " + (r.stderr.decode(errors="replace").strip() or "exit code %d" % r.returncode))
        return r

    def _ask_root(self, *args, stdin=b"", timeout=180, busy_ok=False):
        """Ask the root helper, and get what it gives back. When something is still in use, this raises, or returns None with busy_ok."""
        try:
            r = subprocess.run(["sudo", "-n", self.settings.helper, *map(str, args)], input=stdin, capture_output=True, timeout=timeout)
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            raise SandboxError("Qubane's helper could not finish %s: %s" % (args[0], e))
        said = r.stderr.decode(errors="replace").strip()
        if r.returncode == BUSY and busy_ok:
            return None
        if r.returncode:
            if "password" in said or "authentication" in said or "command not found" in said:
                said += "\nQubane's helper isn't set up. Run install.sh again."
            raise SandboxError("%s: %s" % (args[0], said or "exit code %d" % r.returncode))
        said = "\n".join(line for line in said.splitlines() if line.strip() and not line.startswith("sudo: "))  # some systems have sudo say something each time
        if said:  # it worked, but not all of it
            log.warning("%s %s: %s", args[0], args[1] if len(args) > 1 else "", said)
        return r.stdout

    def _root(self, *args, **options):
        """The same, when only whether it worked matters: False when something is still in use."""
        return self._ask_root(*args, **options) is not None

    @contextlib.contextmanager
    def _lock(self, name, shared=False, wait=True):
        """One change at a time for each chat, also between the command line and the web page.
        Gives True, or False when it can't be had without waiting."""
        if not re.fullmatch(r"[a-z0-9]{6,32}(\.(busy|install))?|network", str(name)):
            raise SandboxError("There is no chat %s." % str(name)[:40])
        with open(os.path.join(self.settings.data, "locks", name), "a") as f:
            try:
                fcntl.flock(f, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            yield True

    def _dir(self, cid, *more):
        return os.path.join(self.settings.data, "chats", cid, *more)

    @staticmethod
    def container(cid):
        return "qubane-" + cid

    def chat(self, cid):
        chat = self.store.chat(cid)
        if not chat:
            raise SandboxError("There is no chat %s." % str(cid)[:40])
        return chat

    def _status(self, cid):
        """"running", "stopped" or None when there is no container. Raises when Docker can't say."""
        r = self._docker("container", "inspect", "-f", "{{.State.Running}}", self.container(cid), check=False)
        if r.returncode:
            text = r.stderr.decode(errors="replace").strip()
            if "no such container" in text.lower():
                return None
            raise SandboxError("Docker: " + text)
        return "running" if r.stdout.strip() == b"true" else "stopped"

    def _current(self, cid):
        """Like _status(), after removing a container that has to be made again: one that an older version of Qubane made,
        which can't see or change what is shared with it, or one made before the graphics card or 32-bit programs were allowed or not."""
        status = self._status(cid)
        if status:
            memory, cpus, *made = self._docker("container", "inspect", "-f", '{{.HostConfig.Memory}} {{.HostConfig.NanoCpus}} {{index .Config.Labels "qubane.setup"}} gpu={{index .Config.Labels "qubane.gpu"}} 32={{index .Config.Labels "qubane.32"}}', self.container(cid)).stdout.decode().split()
            if made != [SETUP, "gpu=" + "1" * self._gpu(cid), "32=" + "1" * self.bits32(cid)]:
                self._stop(cid)
                self._keep_packages(cid)
                self._remove_container(cid)
                return None
            self._fit(cid, status == "running", int(memory), int(cpus))
        return status

    def _fit(self, cid, running, memory, cpus):
        """Give a container that is there the limits it should have now. Memory is only taken away while it doesn't run, or what runs would be killed."""
        want, cores = self.limits(cid)
        want = max(want << 20, memory) if running else want << 20
        if memory and cpus and (want, round(cores * 1e9)) != (memory, cpus):  # 0: this Linux can't limit it
            r = self._docker("update", "--cpus", "%g" % cores, "--memory", str(want), "--memory-swap", str(want), self.container(cid), check=False)
            if r.returncode:
                log.warning("the limits of chat %s: %s", cid, r.stderr.decode(errors="replace").strip())

    def fit(self, cid):
        """The same at once, for the chat and its subagents."""
        for one in [cid] + self.store.children(cid):
            with self._lock(one):
                if self._status(one) == "running":
                    self._current(one)
                if one == cid and os.path.ismount(self._dir(cid, "workspace")):
                    self._disk_up(cid, "workspace")

    def in_use(self, cid):
        """The memory that the running container uses, in MB."""
        numbers = self._told_of_memory(cid)
        return round(max(0, numbers["used"] - numbers["cache"]) / 1048576) if numbers else None

    def _told_of_memory(self, cid):
        """What Linux counts for the running container: memory in use, and how often a program was killed because there was none left."""
        for again in (False, True):
            try:
                if again or cid not in self.counted:
                    pid = int(self._docker("container", "inspect", "-f", "{{.State.Pid}}", self.container(cid)).stdout)
                    with open("/proc/%d/cgroup" % pid) as f:
                        places = dict(line.rstrip("\n").split(":", 2)[1:] for line in f)
                    old = next((p for names, p in places.items() if "memory" in names.split(",")), None)
                    self.counted[cid] = "/sys/fs/cgroup" + ("/memory" + old if old else places[""]), bool(old)
                place, old = self.counted[cid]

                def read(name):
                    with open("%s/%s" % (place, name)) as f:
                        return f.read()
                events = dict(line.split() for line in read("memory.oom_control" if old else "memory.events").splitlines())
                stat = dict(line.split() for line in read("memory.stat").splitlines())
                return {"used": int(read("memory.usage_in_bytes" if old else "memory.current")), "cache": int(stat["total_inactive_file" if old else "inactive_file"]),
                        "killed": int(events["oom_kill"]), "limit": None if old else int(events["oom"])}
            except (SandboxError, OSError, ValueError, KeyError):
                self.counted.pop(cid, None)
        return None

    def _gpu(self, cid):
        return bool(self.chat(cid)["gpu"]) and gpu_here()

    def set_gpu(self, cid, on):
        """Give the chat the graphics card, or take it back. That needs a new container, made at the next start."""
        if on and not gpu_here():
            raise SandboxError("WSL doesn't offer a graphics card here: %s is missing. Install the newest driver for it in Windows, and then run: wsl --update" % GPU)
        self._switch(cid, gpu=int(bool(on)))

    def _switch(self, cid, **values):
        with self._lock(cid):
            self.store.update(cid, **values)
            self._current(cid)  # removes it, so the new one is made at the next use

    def bits32(self, cid):
        """Can 32-bit programs run in this chat's container? Its subagents go along with it."""
        chat = self.chat(cid)
        while chat["parent"]:
            chat = self.chat(chat["parent"])
        return bool(chat["bits32"]) and BITS32

    def set_bits32(self, cid, on):
        if on and not BITS32:
            raise SandboxError("This only works on PCs with an Intel or AMD processor.")
        self._switch(cid, bits32=int(bool(on)))

    def _rules(self, cid):
        """The list of what programs may ask of Linux. Docker wants it as a file."""
        if not self.bits32(cid):
            return SECCOMP
        with open(SECCOMP, encoding="utf-8") as f:
            rules = json.load(f)
        next(a for a in rules["archMap"] if a["architecture"] == "SCMP_ARCH_X86_64")["subArchitectures"] = ["SCMP_ARCH_X86"]
        fd, name = tempfile.mkstemp(dir=self._dir(cid), prefix="seccomp-")
        with open(fd, "w", encoding="utf-8") as f:
            json.dump(rules, f)
        return name

    def offline(self, cid):
        """Is the internet off for this chat? Its subagents go along with it."""
        chat = self.chat(cid)
        while chat["parent"]:
            chat = self.chat(chat["parent"])
        return bool(chat["offline"])

    def set_offline(self, cid, on):
        """Take the network from the chat's container and those of its subagents, or give it back. Programs in them go on.
        The browser uses the same network, so this counts for it too."""
        with self._lock(cid):
            self.store.update(cid, offline=int(bool(on)))
            wrong = None
            for one in [cid] + self.store.children(cid):
                with self._lock(one) if one != cid else contextlib.nullcontext():
                    try:
                        if self._status(one) == "running":  # else the next start looks at it
                            self._reconnect(one, None if on else self._network_up())
                    except SandboxError as e:
                        wrong = wrong or e
                        if on:  # rather not running than still connected
                            with contextlib.suppress(SandboxError):
                                self._stop(one)
            if wrong:
                raise wrong

    # -- system packages. They are in the container itself, so they'd go with it. Each chat that installed some gets an
    # image of its own with them, which its next container and those of its subagents are made from.

    @staticmethod
    def _own_image(cid):
        return "qubane-chat:" + cid

    def _has_image(self, name):
        return not self._docker("image", "inspect", name, check=False).returncode

    def _keep_packages(self, cid):
        """Save what was installed since the last time. Does nothing when there is nothing new."""
        with self._lock(cid + ".install"):
            chat, name = self.store.chat(cid), self._own_image(cid)
            if not chat or chat["parent"] or chat["system"] == "saved" and self._has_image(name):
                return
            size = self._system_size(cid)
            if chat["system"] != "changed" and size < 1:  # nothing from before Qubane kept track of it either
                return
            before = self._docker("image", "inspect", "-f", "{{.Id}}", name, check=False).stdout.decode().strip()
            self._docker("commit", "--pause=false", "--change", "LABEL qubane.before=%d qubane.packages=%s" % (size, cid), self.container(cid), name, timeout=900)
            self.store.update(cid, system="saved")
            if before:
                self._docker("rmi", before, check=False)

    def _system_size(self, cid):
        """How many MB the chat's own system packages take: in its container, and in the image that was made from."""
        r = self._docker("container", "inspect", "-s", "-f", '{{.SizeRw}} {{index .Config.Labels "qubane.before"}}', self.container(cid), check=False)
        return sum(int(n) / (1 if i else 1048576) for i, n in enumerate(r.stdout.decode().split()) if n.isdigit())

    def _keep_soon(self, cid):
        def work():
            try:
                self._keep_packages(cid)
            except Exception as e:  # it is tried again before the container is replaced
                log.warning("the packages of chat %s could not be saved: %s", cid, e)
        threading.Thread(target=work, daemon=True).start()

    def _drop_image(self, cid):
        """For a chat that goes, or that starts over: its packages go as well."""
        if self._has_image(self._own_image(cid)):
            self._docker("rmi", "-f", self._own_image(cid), check=False)
        self._sweep_images(cid)

    def _sweep_images(self, cid):
        """Earlier versions of a chat's image that a subagent was still using when the next one was made."""
        for image in set(self._docker("images", "-q", "--no-trunc", "--filter", "dangling=true", "--filter", "label=qubane.packages=" + cid, check=False).stdout.decode().split()):
            self._docker("rmi", image, check=False)

    @contextlib.contextmanager
    def using(self, cid):
        """While this lasts, the chat counts as in use: it isn't stopped for being idle."""
        with self._lock(cid + ".busy", shared=True):
            try:
                yield
            finally:
                if self.store.chat(cid):
                    self.store.update(cid, used=time.time())

    def _exec(self, cid, *command, root=False, cwd="/", env=(), **options):
        """Run one of Qubane's own commands in the container, never a program the model put there."""
        args = ["exec", "-w", cwd, "-e", "PATH=" + SAFE_PATH]
        for e in env:
            args += ["-e", e]
        if root:
            args += ["-u", "0:0", "-e", "HOME=/root"]
        if "stdin" in options:
            args.append("-i")
        return self._docker(*args, self.container(cid), *command, **options)

    def _python(self, cid, program, *args, **options):
        return self._exec(cid, "/usr/bin/python3", "-I", "-c", program, *map(str, args), **options)

    # ---------------------------------------------------------------- chats

    def create(self, title="New chat"):
        title = " ".join(title.split()) or "New chat"
        return self.store.new_chat(title, titled=int(title != "New chat"))

    # -- subagents

    def _carry(self, source, target, pack, unpack):
        """Copy files from one container to another. Both ends are inside a container, so no link in them leads anywhere."""
        side = lambda cid, *command: ["docker", "exec", "-i", "-w", "/workspace", "-e", "PATH=" + SAFE_PATH, self.container(cid), "/bin/bash", "-c", *command]
        with tempfile.TemporaryFile() as said:
            with subprocess.Popen(side(source, *pack), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=said) as a:
                b = subprocess.run(side(target, *unpack), stdin=a.stdout, capture_output=True, timeout=1800)
            said.seek(0)
            wrong = b.stderr if b.returncode else said.read() if a.returncode else None
        if wrong is not None:
            raise SandboxError("The files could not be copied: " + wrong.decode(errors="replace").strip()[-300:])

    def find(self, cid, paths):
        """The full paths of files and folders that a subagent is to get."""
        self.start(cid)
        r = self._python(cid, inside.FIND, *paths, check=False)
        if r.returncode:
            raise SandboxError(r.stderr.decode(errors="replace").strip()[-300:] or "The files could not be found.")
        return json.loads(r.stdout)

    @staticmethod
    def copied_to(path):
        """Where a picked file is for the subagent. What isn't from the workspace keeps its whole path in there."""
        return path if path == "/workspace" or path.startswith("/workspace/") else "/workspace" + path

    def give_copy(self, parent, child, files=None):
        """A subagent with files of its own starts with a copy of the chat's workspace, without what earlier ones gave back, or with only these files."""
        self.start(parent)
        self.start(child)
        if files is not None:
            return self._carry(parent, child, ['tar -C / --ignore-failed-read -cf - -- "$@" || [ $? = 1 ]', "sh", *(f[1:] for f in files)],
                               ["set -o pipefail; tar -xf - --transform='s,^workspace\\(/\\|$\\),./,S' && " + LISTED + " > /home/agent/.qubane-listed"])
        self._carry(parent, child, ["tar -cf - --exclude=./agents . || true"], ["set -o pipefail; tar -xf - && " + LISTED + " > /home/agent/.qubane-listed"])  # what can't be read stays with the chat

    def take_back(self, child, parent, name):
        """What it made or changed goes to /workspace/agents/<name>. Returns that folder, or None when there is nothing, the names
        of files it deleted, and those of files that it can't read itself, which stay with it. Each comes back only once. None for
        the deleted ones when it isn't known what it began with. Then all its files come."""
        name = paths.safe_name(name)
        self.start(parent)
        self.start(child)
        self._exec(child, "/bin/bash", "-c", EARLIER, cwd="/workspace")
        self._exec(child, "/bin/bash", "-c", "set -o pipefail; " + LISTED + " > /tmp/.qubane-now", cwd="/workspace")
        made, gone, closed = json.loads(self._python(child, inside.MADE, cwd="/workspace").stdout)
        where = None
        if made:
            try:
                where = self._exec(parent, "/bin/bash", "-c", 'mkdir -p /workspace/agents && n="$1"; i=2; while ! e=$(mkdir "/workspace/agents/$n" 2>&1); do [ -e "/workspace/agents/$n" ] && [ $i -lt 100 ] || { echo "$e" >&2; exit 1; }; n="$1-$i"; i=$((i+1)); done; echo "/workspace/agents/$n"', "sh", name)
                where = where.stdout.decode().strip()
                self._carry(child, parent, ["tar -cf - --null -T /tmp/.qubane-made || [ $? = 1 ]"], ['tar -xf - -C "$1"', "sh", where])
            except SandboxError as e:
                if where:  # it's all tried again, so half of it would only be in the way
                    self._exec(parent, "/bin/rm", "-rf", "--", where, check=False)
                if re.search("No space left on device|: Wrote only ", str(e)):
                    raise SandboxError("There is no space left in it. Delete what isn't needed there first.")
                raise
        self._exec(child, "/bin/sh", "-c", "cd /home/agent && cp /tmp/.qubane-next .qubane-new && mv .qubane-new .qubane-listed", check=False)  # its disk can be full
        return where, gone and some(*gone), some(*closed)

    def drop_files(self, cid):
        """A subagent that is done: its container and disks go, its messages stay."""
        with self._lock(cid):
            self._stop(cid)
            self._remove_container(cid)
            self._root("purge", cid, busy_ok=True, timeout=3600)
            self.store.update(cid, state="expired")
        self._sweep_images(self.chat(cid)["parent"] or cid)

    def list(self):
        running = set(self._docker("ps", "--filter", "label=qubane.chat", "--format", "{{.Names}}").stdout.decode().split())
        return [dict(c, running=self.container(c["id"]) in running, folders=self.store.folders(c["id"])) for c in self.store.chats()]

    def start(self, cid):
        """Make sure the chat's container runs with the network block and exactly the folders it should have.
        Returns {"new_container": bool, "files_lost": bool, "problems": [text about folders that aren't shared now]}.
        files_lost stays true until told_files_lost() is called."""
        if cid is not None and getattr(self.checked, "cid", None) == cid:
            return {"new_container": False, "files_lost": False, "problems": [], "not_shared": {}}
        chat = self.chat(cid)
        if chat["parent"] and any(f["kind"] == "chat" for f in self.store.folders(cid)):  # its folders come from that chat's container
            with self._lock(chat["parent"]):
                if self._status(chat["parent"]) != "running":
                    self._start(chat["parent"])
        with self._lock(cid):
            return self._start(cid)

    @contextlib.contextmanager
    def ready(self, cid):
        """Start the chat once for everything one tool call does in this thread. Gives what start() returns."""
        result = self.start(cid)
        self.checked.cid = cid
        try:
            yield result
        finally:
            self.checked.cid = None

    def told_packages_lost(self, cid):
        self.store.update(cid, packages="[]")

    def told_files_lost(self, cid):
        self.store.update(cid, files_lost=0)

    def _start(self, cid):
        chat = self.chat(cid)
        status = self._current(cid)
        if status == "running":
            self._network_up()
            if self.offline(cid):  # Qubane may have been stopped just before it could take the network away
                self._reconnect(cid, None)
        else:
            if not os.path.exists(self._dir(cid, "workspace.img")):
                self._check_free_space()
                if chat["state"] != "new":
                    self.store.update(cid, files_lost=1)
            if chat["parent"] and chat["mode"] != "picked":
                self._disk_up(chat["parent"], "workspace")
                self._disk_up(chat["parent"], "archive")
            for which in ("workspace", "temp") if chat["parent"] else ("workspace", "temp", "archive"):
                self._disk_up(cid, which, fresh=True)
            if os.path.exists(self._dir(cid, "changes.img")):
                self._disk_up(cid, "changes", fresh=True)
            self.skills.lend(chat["parent"] or cid)
            self._root("hub-down", cid)  # left over when a container ended by itself
            self._root("hub-up", cid)
            network = self._network_up()
            if status is None:
                self._create_container(cid)
            if status is not None or self.offline(cid):
                self._reconnect(cid, network)
            self._docker("start", self.container(cid))
        self.store.update(cid, used=time.time(), state="ready")
        synced = self._sync(cid)
        if status is None and chat["parent"] and chat["mode"] != "picked":
            self._python(cid, inside.SEE_PACKAGES, PARENT, check=False)
        return {"new_container": status is None, "files_lost": bool(self.chat(cid)["files_lost"]), "packages_lost": self._packages_lost(cid, status is None),
                "problems": list(synced["problems"].values()), "not_shared": synced["problems"]}

    def _packages_lost(self, cid, made_again):
        """The packages the model installed that aren't there any more, because the container and their image were deleted."""
        chat = self.chat(cid)
        names = json.loads(chat["packages"] or "[]")
        if made_again and names and (chat["system"] == "changed" or not self._has_image(self._own_image(cid))):
            self.store.update(cid, system="lost")
            chat = self.chat(cid)
        return names if chat["system"] == "lost" else []

    def _disk_size(self, cid, which):
        """In MB. A subagent's workspace can be as large as that of its chat, because it may get a copy of that."""
        chat = self.chat(cid)
        own = self.chat(chat["parent"])["workspace_gb"] if chat["parent"] else chat["workspace_gb"]
        return round(own * 1024) if which == "workspace" and own else getattr(self.settings, which + "_mb")

    def _disk_up(self, cid, which, fresh=False):
        """fresh: nothing uses the disk now, so this is the moment to enlarge it when the setting was raised."""
        os.makedirs(self._dir(cid), exist_ok=True)
        size = self._disk_size(cid, which)
        with contextlib.suppress(OSError):
            if fresh and os.path.getsize(self._dir(cid, which + ".img")) < size * 1048576:
                self._root("disk-down", cid, which, busy_ok=True)  # open in Explorer: next time
        self._root("disk-up", cid, which, size)

    def _check_free_space(self):
        # Inside WSL the disk looks almost empty even when C: is full, so look at C: itself when it's there.
        for place in ("/mnt/c", self.settings.data):
            if place == "/mnt/c" and not os.path.ismount(place):
                continue
            free = shutil.disk_usage(place).free / 1024 ** 3
            if free < self.settings.min_free_gb:
                raise SandboxError("Only %.1f GB is free on %s, and Qubane leaves the last %g GB alone. Free some space, or lower min_free_gb in %s."
                                   % (free, "C:" if place == "/mnt/c" else "the disk", self.settings.min_free_gb, self.settings.file))

    def _network_up(self):
        """Set up the network and its block, and return the network's ID. Without the block, nothing starts."""
        name = self.settings.network
        with self._lock("network"):
            r = self._docker("network", "inspect", name, check=False)
            if r.returncode:
                if "no such network" not in r.stderr.decode(errors="replace").lower() and "not found" not in r.stderr.decode(errors="replace").lower():
                    raise SandboxError("Docker: " + r.stderr.decode(errors="replace").strip())
                self._docker("network", "create", "--driver", "bridge", "--ipv6=false", "--label", "qubane.network=1",
                             "--opt", "com.docker.network.bridge.name=qubane0",
                             "--opt", "com.docker.network.bridge.enable_icc=false", name)
                r = self._docker("network", "inspect", name)
            info = json.loads(r.stdout)[0]
            options = info.get("Options") or {}
            if info.get("Driver") != "bridge" or info.get("EnableIPv6") or options.get("com.docker.network.bridge.name") != "qubane0" \
                    or options.get("com.docker.network.bridge.enable_icc") != "false":
                raise SandboxError("There is a Docker network called %s that Qubane didn't make, so the network block would not work. "
                                   "If you don't need it, remove it with: docker network rm %s" % (name, name))
            self._root("network-up", *self.settings.block)
        return info["Id"]

    def _reconnect(self, cid, network):
        """Connect a container to the network, or to none when the chat is offline. After "docker network prune" an older one
        still points at a network that is gone."""
        r = self._docker("container", "inspect", "-f", "{{json .NetworkSettings.Networks}}", self.container(cid))
        have = json.loads(r.stdout) or {}
        name, offline = self.settings.network, self.offline(cid)
        if not offline and list(have) == [name] and have[name].get("NetworkID") in (network, ""):
            return
        for other in have:
            self._docker("network", "disconnect", "-f", other, self.container(cid), check=offline)
        if not offline:
            self._docker("network", "connect", name, self.container(cid))

    def limits(self, cid=None):
        """The memory in MB and the cores for this chat's container, or for one like that of a chat. A subagent gets half of what its chat has."""
        chat = self.chat(cid) if cid else {"parent": None, "memory_gb": 0, "cpus": 0}
        own, part = self.chat(chat["parent"]) if chat["parent"] else chat, 2 if chat["parent"] else 1
        (total, cores), usual = machine(), automatic()
        memory, cpus = (own[name] or getattr(self.settings, name) or usual[name] for name in ("memory_gb", "cpus"))
        return int(min(memory * 1024, total)) // part, round(max(0.5, min(cpus, cores) / part), 2)

    def browser_memory(self):
        total = machine()[0]
        return "%dm" % (min(self.settings.browser_gb * 1024, total) if self.settings.browser_gb else min(3072, max(1024, total * 3 // 8)))

    def _create_container(self, cid):
        s, chat = self.settings, self.chat(cid)
        if chat["parent"] and self._status(chat["parent"]):
            self._keep_packages(chat["parent"])
        image = next((i for i in (self._own_image(chat["parent"] or cid), s.image) if self._has_image(i)), None)
        if not image:
            self.images.begin("base")
            raise SandboxError("Qubane is still getting %s. Try it again in a moment." % self.images.text("base"))
        disk, temp, archive = self._dir(cid, "workspace"), self._dir(cid, "temp"), self._dir(chat["parent"] or cid, "archive")
        work = "%s/files" % (self._dir(chat["parent"], "workspace") if chat["mode"] == "read" else disk)
        (memory, cpus), rules = self.limits(cid), self._rules(cid)
        args = ["create", "--name", self.container(cid), "--label", "qubane.chat=" + cid, "--label", "qubane.setup=" + SETUP, "--hostname", "qubane",
                "--init", "--restart", "no", "--log-driver", "none", "--user", "%d:%d" % (self.uid, self.gid),
                "--label", "qubane.32=" + "1" * self.bits32(cid), "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--security-opt", "seccomp=" + rules,
                "--cpus", "%g" % cpus, "--memory", "%dm" % memory, "--memory-swap", "%dm" % memory,
                "--pids-limit", str(s.max_processes), "--network", s.network, "--tmpfs", "/run/lock:size=1m"]
        # --mount refuses to start when a folder is missing, where -v would quietly make a new, unlimited one.
        for source, target in ((work, "/workspace"), (disk + "/home", "/home/agent"), (temp + "/files", "/tmp"),
                               (temp + "/files", "/var/tmp"), *([] if chat["mode"] == "picked" else [(archive + "/files", "/archive")])):
            closed = chat["parent"] and (target == "/archive" or chat["mode"] == "read" and target == "/workspace")
            args += ["--mount", "type=bind,src=%s,dst=%s%s" % (source, target, ",readonly" if closed else "")]
        programs = PROGRAMS
        if chat["parent"] and chat["mode"] != "picked":
            args += ["--mount", "type=bind,src=%s/home,dst=%s,readonly" % (self._dir(chat["parent"], "workspace"), PARENT)]
            programs += ":%s/.local/bin:%s/.npm-global/bin" % (PARENT, PARENT)
        if self._gpu(cid):
            args += ["--label", "qubane.gpu=1", "--device", GPU, "--mount", "type=bind,src=%s,dst=%s,readonly" % (GPU_FILES, GPU_FILES), "--env", "LD_LIBRARY_PATH=%s/lib" % GPU_FILES]
            programs += ":%s/lib" % GPU_FILES  # nvidia-smi
        else:
            args += ["--label", "qubane.gpu=", "--env", "LD_LIBRARY_PATH="]  # an image made from a container has what that one had
        args += ["--env", "PATH=" + programs]
        if chat["mode"] != "picked":
            args += ["--mount", "type=bind,src=%s,dst=/skills,readonly" % self.skills.folder(chat["parent"] or cid)]
        # /shared itself is read-only. Each folder that appears in it later has its own level.
        args += ["--mount", "type=bind,src=%s/%s/shared,dst=/shared,readonly,bind-recursive=writable,bind-propagation=rslave" % (HUBS, cid)]
        for cap in CAPS:
            args += ["--cap-add", cap]
        for server in s.dns:
            args += ["--dns", server]
        try:
            self._docker(*args, image)
        finally:
            if rules != SECCOMP:
                os.remove(rules)

    def _remove_container(self, cid):
        if self.browsers:
            self.browsers.close(cid, where=True)
        with self._lock(cid + ".install"):  # its packages may just be being saved
            r = self._docker("rm", "-f", self.container(cid), check=False)
        if r.returncode and "no such container" not in r.stderr.decode(errors="replace").lower():
            raise SandboxError("Docker: " + r.stderr.decode(errors="replace").strip())
        if self._status(cid) is not None:
            raise SandboxError("Docker could not remove this chat's container.")

    def stop(self, cid):
        self.chat(cid)
        with self._lock(cid):
            self._stop(cid)

    def _stop(self, cid):
        if self.browsers:
            self.browsers.close(cid, where=True)
        for child, _ in self._see_through(cid):  # it has folders of this chat open
            with self._lock(child):
                self._stop(child)
        if self._status(cid) == "running":
            self._docker("stop", "-t", "2", self.container(cid))
        self._root("hub-down", cid)

    def delete(self, cid, keep_archive=True):
        """Delete a chat, its container and its workspace, and those of its subagents. Anything in /archive is copied to a
        new folder in ~/qubane/archive first. Returns that folder, or None when there was nothing to keep."""
        chat, kept, children = self.chat(cid), None, self.store.children(cid)
        in_use = "Files of this chat are open in another program, such as Explorer or an editor. Close it, then delete the chat again."
        partial = os.path.join(self.settings.data, "archive", ".%s.partial" % cid)
        with self._lock(cid):
            made = [c for c in children if os.path.exists(self._dir(c))]  # the others are done, or worked in this chat's container
            for child in made:
                with self._lock(child):
                    self._stop(child)
            self._stop(cid)
            if any(self._root("disk-down", cid, which, busy_ok=True) is False for which in ("workspace", "temp", "changes", "archive")):
                raise SandboxError(in_use)  # before anything is deleted
            if os.path.exists(self._dir(cid, "archive.img")):
                if keep_archive:
                    self._disk_up(cid, "archive")
                    try:
                        self._root("archive-out", cid, timeout=3600)
                    except SandboxError as e:
                        raise SandboxError("The archive could not be copied, so nothing was deleted. %s" % e)
                else:
                    self._root("archive-drop", cid)
            for child in children:
                if child in made:
                    self.delete(child, keep_archive=False)
                else:
                    self.store.delete_chat(child)
                    self._drop_locks(child)
            self._remove_container(cid)
            if self._root("purge", cid, busy_ok=True, timeout=3600) is False:
                self._root("archive-drop", cid)
                raise SandboxError(in_use)
            if os.path.isdir(partial):
                if os.listdir(partial):
                    base = kept = os.path.join(self.settings.data, "archive", "%s-%s" % (paths.safe_name(chat["title"]), cid))
                    n = 2
                    while os.path.lexists(kept):
                        kept, n = "%s-%d" % (base, n), n + 1
                    os.rename(partial, kept)
                else:
                    os.rmdir(partial)
            self._drop_image(cid)
            self.store.delete_chat(cid)
        self._drop_locks(cid)
        return kept

    def _drop_locks(self, cid):
        for name in (cid, cid + ".busy", cid + ".install"):
            with contextlib.suppress(OSError):
                os.remove(os.path.join(self.settings.data, "locks", name))

    def stop_idle(self, now=None, only=None):
        """Stop containers that weren't used for a while and have no command running. Returns their IDs."""
        minutes, done = self.settings.idle_stop_minutes, []
        limit = (now or time.time()) - minutes * 60
        for chat in self.store.chats() if minutes else ():
            cid = chat["id"]
            if any((self.store.chat(c) or chat)["used"] > limit for c, _ in self._see_through(cid)):
                continue  # a subagent works with its folders
            if any((self.store.chat(c) or chat)["working"] for c in self.store.children(cid)):
                continue  # or in its container
            if chat["used"] > limit or only and cid != only or self.browsers and self.browsers.in_use(cid):
                continue
            if self.store.has_tasks(cid, once_before=(now or time.time()) + 86400):
                continue  # The model may be waiting for a program that runs in it
            with contextlib.suppress(SandboxError), self._lock(cid), self._lock(cid + ".busy", wait=False) as free:
                if free and self.chat(cid)["used"] <= limit and self._status(cid) == "running":
                    self._stop(cid)
                    done.append(cid)
        return done

    def expire(self, now=None, only=None):
        """Delete the container and workspace of stopped chats that weren't used for a while. The history and
        the archive stay, and so do the files of pinned chats and of those with a task, also a paused one.
        One chat that can't be cleaned up doesn't hold up the others. Returns their IDs."""
        days, done = self.settings.expire_days, []
        limit = (now or time.time()) - days * 86400
        for chat in self.store.chats() if days else ():  # one that was used in the future, by a clock that was wrong, just stays
            cid = chat["id"]
            if chat["state"] != "ready" or chat["used"] > limit or only and cid != only:
                continue
            if any(c and (c["pinned"] or self.store.has_tasks(c["id"], paused=True)) for c in (self.store.chat(cid), self.store.chat(chat["parent"]))):  # a subagent goes along with its chat
                continue
            if chat["working"]:  # in persistent mode it can wait for longer than that, such as for a spending limit
                continue
            if any(self.store.base(cid, f["name"]) for f in self.store.folders(cid) if f["level"] == "review"):
                continue  # changes that you haven't looked at
            if self.store.users_of(self._dir(cid)):
                continue  # another chat works with its files
            with contextlib.suppress(SandboxError), self._lock(cid):
                chat = self.chat(cid)
                if chat["used"] > limit or chat["pinned"] or self._status(cid) == "running":
                    continue
                self._root("hub-down", cid)
                if any(self._root("disk-delete", cid, which, busy_ok=True) is False for which in ("temp", "workspace")):
                    continue  # open in Explorer or an editor: next time
                self._remove_container(cid)
                self._drop_image(cid)
                self.store.update(cid, state="expired", system="")
                done.append(cid)
        return done

    def open_folder(self, cid, archive=False):
        """The chat's files as a folder in WSL, for opening in Explorer. Works while the container is stopped."""
        self.chat(cid)
        which = "archive" if archive else "workspace"
        with self._lock(cid):
            chat = self.chat(cid)  # again: it may have been deleted while this waited
            if not os.path.exists(self._dir(cid, which + ".img")):
                if chat["state"] != "new":
                    raise SandboxError("This chat's files were deleted after it wasn't used for %g days. "
                                       "Its archive is still there." % self.settings.expire_days)
                self._check_free_space()
            self._disk_up(cid, which)
            self.store.update(cid, used=time.time())
        return self._dir(cid, which, "files")

    def list_files(self, cid, archive=False, path=""):
        """What is in one folder of the workspace or the archive, without starting the container.
        Returns {"entries": [[name, "folder", "file" or "other", bytes]], "more": how many aren't listed}."""
        self.chat(cid)
        which = "archive" if archive else "workspace"
        if not os.path.ismount(self._dir(cid, which)):
            with self._lock(cid):
                self.chat(cid)  # again: it may have been deleted while this waited
                if not os.path.exists(self._dir(cid, which + ".img")):
                    return {"entries": [], "more": 0}
                self._disk_up(cid, which)
        parts = [p for p in path.split("/") if p]
        if ".." in parts or "." in parts:
            raise SandboxError("That isn't a folder.")
        way = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC  # step by step: no link that the model made leads out of it
        fd = None
        try:
            fd = os.open(self._dir(cid, which, "files"), way)
            for part in parts:
                fd, old = os.open(part, way, dir_fd=fd), fd
                os.close(old)
            entries = []
            with os.scandir(fd) as all_of_them:
                for e in all_of_them:
                    try:
                        info = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    kind = "folder" if stat.S_ISDIR(info.st_mode) else "file" if stat.S_ISREG(info.st_mode) else "other"
                    entries.append([e.name.encode("utf-8", "surrogateescape").decode("utf-8", "replace"), kind, info.st_size])
                    if len(entries) >= 20000:
                        break
        except OSError as e:
            raise SandboxError("%s: %s" % (path or which, e.strerror))
        finally:
            if fd is not None:
                os.close(fd)
        entries.sort(key=lambda e: (e[1] != "folder", e[0].casefold(), e[0]))
        return {"entries": entries[:500], "more": max(0, len(entries) - 500)}

    def usage(self, cid):
        out = {}
        for which in ("workspace", "temp", "archive"):
            where = self._dir(cid, which)
            if os.path.isdir(where) and os.path.ismount(where):
                d = shutil.disk_usage(where)
                out[which] = {"used_mb": round(d.used / 1048576, 1), "total_mb": round(d.total / 1048576, 1)}
                with contextlib.suppress(OSError):
                    out[which]["grows"] = os.path.getsize(where + ".img") < self._disk_size(cid, which) * 1048576
        out["system_packages_mb"] = round(self._system_size(cid), 1)
        return out

    # ---------------------------------------------------------------- shared folders

    def look_at_folder(self, path, level="read"):
        """What sharing this path would mean, for showing before the person decides.
        Returns {"kind", "path", "risk": None, "broad" or "never", "reason", "warnings"}."""
        if level not in LEVELS:
            raise SandboxError("The level must be read, review or write.")
        try:
            folder = paths.resolve(self._to_disk(path))
        except paths.PathProblem as e:
            raise SandboxError(str(e))
        verdict, reason = paths.risk(folder, self.settings.data)
        other = folder.kind == "linux" and paths.of_chat(folder.path, self.settings.data)
        name = "%s %s" % (self.chat(other[0])["title"], other[1]) if other and not other[2] else folder.base
        return {"kind": folder.kind, "path": folder.path, "name": name, "linked": folder.linked, "risk": verdict, "reason": reason,
                "warnings": [] if verdict == "never" else paths.warnings(folder, level == "write")}

    def recent_folders(self):
        """The folders you shared before, the last one first, with the access they had then."""
        return [{"name": paths.Folder(r["kind"], r["path"]).base, "path": r["path"], "level": r["level"], "gone": self._gone(r["kind"], r["path"])} for r in self.store.recent()]

    def browse(self, path):
        try:
            return places.inside(path, self.settings.data)
        except paths.PathProblem as e:
            raise SandboxError(str(e))

    def _to_disk(self, path):
        """A path in the folder of another chat. Its disk has to be there to look into it, and the folder of the chat
        itself, or of its disk, stands for the files on it."""
        m = re.search(r"[\\/]chats[\\/]([a-z0-9]{6,32})(?:[\\/]+(workspace|archive)(?:[\\/]+files(?=[\\/]|$))?)?([\\/].*)?$", path.strip().strip("\"'"))
        if not m or not self.store.chat(m[1]) or not m[2] and (m[3] or "").strip("\\/"):
            return path
        which = m[2] or "workspace"
        if not os.path.exists(self._dir(m[1], which + ".img")) or not os.path.isdir(self._dir(m[1])):
            return path
        try:
            before = paths.resolve(path[:path.rindex(m[1]) + len(m[1])].strip().strip("\"'")).path
        except paths.PathProblem:
            return path
        if before != self._dir(m[1]):
            return path
        self._disk_up(m[1], which)
        return self._dir(m[1], which, "files") + (m[3] or "").replace("\\", "/").rstrip("/")

    def add_folder(self, cid, path, level="read", name=None, confirmed=False, seen=None):
        """Share a folder with a chat. Returns {"name", "path", "level", "where", "warnings"}. seen: the real folder that
        the person was shown. A chat that can change a folder above it could put a link in its place meanwhile."""
        self.chat(cid)
        look = self.look_at_folder(path, level)
        if look["risk"] == "never":
            raise SandboxError("This folder can't be shared. " + look["reason"])
        other = look["kind"] == "linux" and paths.of_chat(look["path"], self.settings.data)
        if other and other[0] == cid:
            raise SandboxError("This is the chat's own %s. It has that already, as /%s." % (other[1], other[1]))
        if look["risk"] == "broad" and not confirmed:
            raise NeedsConfirmation(look["reason"], look["path"])
        if seen is not None and seen != look["path"]:
            raise SandboxError("%s leads to another folder now: %s. Nothing was shared." % (seen, look["path"]))
        if seen is None and look["linked"] and not confirmed:
            raise NeedsConfirmation("This is a link, and leads to %s. That folder would be shared." % look["path"], look["path"])
        with self._lock(cid):
            self.chat(cid)
            have = self.store.folders(cid)
            same = next((f for f in have if f["kind"] == look["kind"] and
                         (f["path"] == look["path"] or f["kind"] == "windows" and f["path"].lower() == look["path"].lower())), None)
            if same:
                raise SandboxError("This folder is already shared, as /shared/%s (%s)." % (same["name"], same["level"]))
            name = paths.safe_name(name or look["name"], [f["name"] for f in have])
            running = self._current(cid) == "running"
            # Written down first: if this is interrupted, the next start finishes it, and nothing is shared unseen.
            self.store.add_folder(cid, name, look["kind"], look["path"], level)
            problem = self._sync(cid)["problems"].get(name) if running else None
            if problem:
                self.store.delete_folder(cid, name)
                raise SandboxError(problem)
        if not other:
            self.store.remember_folder(look["kind"], look["path"], level)
        return {"name": name, "path": look["path"], "level": level, "where": "/shared/" + name, "warnings": look["warnings"]}

    def _folder(self, cid, name):
        found = next((f for f in self.store.folders(cid) if f["name"] == name), None)
        if not found:
            raise SandboxError("This chat has no shared folder called %s." % name)
        return found

    def remove_folder(self, cid, name, confirmed=False):
        """Stop sharing a folder. Programs using it are stopped. Returns {"stopped": [names], "restarted": bool}."""
        self.chat(cid)
        with self._lock(cid):
            folder, running = self._folder(cid, name), self._current(cid) == "running"  # first, so nothing is lost or reported as removed when Docker can't be asked
            self._drop_all(cid, folder, False, confirmed)
            self.store.delete_folder(cid, name)
            shutil.rmtree(self._dir(cid, "review", name), ignore_errors=True)
            result = self._sync(cid) if running else {"stopped": [], "restarted": False}
            if os.path.exists(self._dir(cid, "changes.img")):
                with contextlib.suppress(SandboxError):  # only to free the space
                    self._disk_up(cid, "changes")
                    self._root("review-forget", cid, name)
        return {"stopped": result["stopped"], "restarted": result["restarted"]}

    def set_level(self, cid, name, level, confirmed=False):
        """Change what the chat may do with a folder. Returns the same as remove_folder()."""
        self.chat(cid)
        if level not in LEVELS:
            raise SandboxError("The level must be read, review or write.")
        with self._lock(cid):
            folder, running = self._folder(cid, name), self._current(cid) == "running"
            self._drop_all(cid, folder, level == "review", confirmed)
            self.store.set_level(cid, name, level)
            folder = self._folder(cid, name)
            if folder["kind"] != "chat" and not paths.of_chat(folder["path"], self.settings.data):
                self.store.remember_folder(folder["kind"], folder["path"], level)
            result = self._sync(cid) if running else {"stopped": [], "restarted": False, "problems": {}}
            if name in result["problems"]:
                raise SandboxError(result["problems"][name] + "\nIt isn't shared right now. Qubane tries again the next time the chat is used.")
        return {"stopped": result["stopped"], "restarted": result["restarted"]}

    def real_path(self, folder):
        """Where a shared folder is on the PC. A subagent's is written down as a folder of its chat."""
        if folder["kind"] != "chat":
            return folder["path"]
        cid, name = folder["path"].split("/")
        return next((f["path"] for f in self.store.folders(cid) if f["name"] == name), "/shared/" + name)

    @staticmethod
    def _seen_at(kind, path):
        """Where Qubane itself can see a shared folder, or None: a Windows drive may not be mounted in WSL.
        kind "chat" is a folder as another chat sees it, with its changes: a subagent has those of its chat."""
        if kind == "chat":
            return "%s/%s/shared/%s" % (HUBS, *path.split("/"))
        if kind == "linux":
            return path
        return next((os.path.join(where, path[3:].replace("\\", "/")) for where, letter in paths.drive_mounts().items() if letter == path[0].upper()), None)

    def _gone(self, kind, path):
        """True when the folder was deleted, moved or renamed. What was mounted would follow it, even into the recycle bin."""
        other = kind == "linux" and paths.of_chat(path, self.settings.data)
        if other and not os.path.ismount(self._dir(other[0], other[1])):  # the disk of another chat, not in use now
            return not os.path.exists(self._dir(other[0], other[1] + ".img"))
        place = self._seen_at(kind, path)
        try:
            return bool(place) and not stat.S_ISDIR(os.lstat(place).st_mode)
        except (FileNotFoundError, NotADirectoryError):
            return True
        except OSError:  # can't tell, for example because the drive doesn't answer
            return False

    def missing_folders(self, cid):
        """{name: text} for shared folders that aren't there any more. Quick: doesn't ask Docker."""
        return {f["name"]: GONE % (self.real_path(f), f["name"]) for f in self.store.folders(cid) if self._gone(f["kind"], f["path"])}

    def _see_through(self, cid, name=None):
        """The subagents that work with this chat's reviewed folders, or with one of them: [(subagent, folder)]."""
        out = []
        for child in self.store.children(cid):
            chat = self.store.chat(child)
            if chat and chat["state"] == "ready":
                out += [(child, f["name"]) for f in self.store.folders(child) if f["kind"] == "chat" and name in (None, f["name"])]
        return out if name else list({child: None for child, _ in out}.items())

    # -- "review changes"

    def _drop_all(self, cid, folder, stays, confirmed):
        """Before a folder stops being reviewed: what wasn't applied would be lost."""
        if folder["level"] != "review" or stays:
            return
        problem = None
        if os.path.exists(self._dir(cid, "changes.img")):
            try:  # a program in the background may have changed something since
                self._disk_up(cid, "changes")
                self.reviews.note(cid, folder)
            except (SandboxError, OSError, ValueError, KeyError) as e:
                problem = e
        waiting = len(self.store.base(cid, folder["name"]))
        if not waiting and problem and not confirmed:
            raise NeedsConfirmation("Qubane couldn't look for changes of the model there: %s If there are any that you haven't applied, they will be lost." % (str(problem).rstrip(". ") + "."))
        if not waiting and not confirmed and self._commits(cid, folder):
            raise NeedsConfirmation("The model changed the git history there, such as with a commit, but only in its own copy. That will be lost.")
        if waiting and not confirmed:
            raise NeedsConfirmation("The model changed %d file%s there that you haven't applied. %s will be lost." % (waiting, "s"[:waiting != 1], "They" if waiting != 1 else "It"))
        self.store.set_base(cid, folder["name"], {})

    def _commits(self, cid, folder):
        with contextlib.suppress(SandboxError, OSError, ValueError, KeyError):
            return self.reviews.commits(cid, folder)
        return False

    def _reviewed(self, cid, name):
        folder = self._folder(cid, name)
        if folder["level"] != "review":
            raise SandboxError("This folder isn't set to \"review changes\".")
        self._disk_up(cid, "changes")
        return folder

    @contextlib.contextmanager
    def _review_errors(self):
        try:
            yield
        except (OSError, ValueError, KeyError, IndexError) as e:
            raise SandboxError("The changes could not be read: %s" % (getattr(e, "strerror", None) or e))

    def note_changes(self, cid):
        """After the model did something: {name: number of changed files} for the folders that are reviewed."""
        out = {}
        for f in self.store.folders(cid):
            if f["level"] == "review":
                with contextlib.suppress(SandboxError, OSError, ValueError, KeyError):
                    self._disk_up(cid, "changes")
                    out[f["name"]] = self.reviews.note(cid, f)
        return out

    def review(self, cid, name):
        with self._lock(cid), self._review_errors():
            return self.reviews.snapshot(cid, self._reviewed(cid, name))

    def review_difference(self, cid, name, token, n):
        self._folder(cid, name)
        with self._review_errors():
            return self.reviews.difference(cid, name, token, n)

    def review_picture(self, cid, name, token, n, which):
        self._folder(cid, name)
        with self._review_errors():
            return self.reviews.picture(cid, name, token, n, which)

    def review_finish(self, cid, name, token, ids, apply):
        """Write the chosen changes to the real folder, or take them back. Gives {id: None or what went wrong}."""
        with self._lock(cid), self._review_errors():
            folder = self._reviewed(cid, name)
            listed = self.reviews._load(cid, name, token)[1]
            changes = listed["changes"]
            if listed["path"] != folder["path"]:
                raise SandboxError("Another folder is shared under this name now. Look at its changes again.")
            chosen = self.reviews.whole(changes, ids)
            results = self.reviews.apply(cid, folder, token, ids) if apply else {c["id"]: None for c in chosen}
            done = [part for c in chosen if results[c["id"]] is None for part in ([changes[n] for n in c["parts"]] if "parts" in c else [c])]
            drop = [c["path"] for c in done if not c.get("within")]
            # In a folder that the model made again, a missing file means a deleted one. So it's dropped as a whole, or not at all.
            for home in {c["within"] for c in done if c.get("within")}:
                inside_it = [c for c in changes if c.get("within") == home]
                if all(c in done for c in inside_it):
                    drop.append(home)
                elif not apply:
                    mine = [c for c in inside_it if c in done]
                    drop += [c["path"] for c in mine if c["what"] in ("new", "new folder", "link") and not c["now"]]
                    self._put_back(cid, folder, [c for c in mine if c["now"]], results)
            # A folder that took the place of a file hides what is there now. So it goes along, but what wasn't chosen, or can't be, such as .git, stays in it.
            stamps, idle = self.reviews.stamps(cid, name, token)
            homes = tuple(p + "/" for p in listed.get("made", ()) if p not in drop)
            gone = {"/".join(parts[:n]) for c in done if c["path"].startswith(homes) for parts in [c["path"].split("/")] for n in range(1, len(parts) + 1)}
            drop += [p[:-1] for p in homes if p[:-1] in gone]
            self._drop(cid, folder, drop, {p: s for p, s in stamps.items() if p in gone or not p.startswith(homes)}, idle)
            return results

    def _put_back(self, cid, folder, changes, results):
        """Files in a folder that the model deleted and made again. They come back as copies."""
        if not changes:
            return
        self._start(cid)  # the lock is already ours
        self.checked.cid = cid
        try:
            self._write_back(cid, folder, changes, results)
        finally:
            self.checked.cid = None

    def _write_back(self, cid, folder, changes, results):
        for c in changes:
            try:
                with self.reviews._real(dict(folder, chat=cid)) as real:
                    if c.get("folder"):
                        raise OSError("Take the whole folder %s back instead." % c["within"])
                    from .review import read
                    self.write_file(cid, "/shared/%s/%s" % (folder["name"], c["path"]), read(real, c["path"], 1 << 28))
            except (OSError, SandboxError) as e:
                results[c["id"]] = str(e)

    def _drop(self, cid, folder, done, stamps, idle):
        """Take changes out of the model's layer, so it sees the real files again. Needs the folder for a moment: when a
        program is using it, this waits until the next step. Only what you saw goes: what the model wrote since then stays.
        idle: what is in the layer without being a change. real: what the file was like then, to notice when you change it."""
        name = folder["name"]
        base = self.store.base(cid, name)
        left = [p for p in base if p not in done and not any(p.startswith(d + "/") for d in done)]
        now = {}
        with contextlib.suppress(OSError), self.reviews._real(dict(folder, chat=cid)) as real:
            now = {p: {"real": look(real, p)} for p in done}
        waiting = json.loads(folder.get("drops") or "[]") + [{**now.get(p, {}), "path": p, "seen": {q: s for q, s in stamps.items() if q == p or q.startswith(p + "/")}} for p in done] \
            + [{"path": p, "seen": {p: stamps[p]}} for p in idle if p in stamps]
        self.store.set_base(cid, name, {p: base[p] for p in left})
        self.store.set_drops(cid, name, waiting)
        if self._current(cid) == "running":
            self._sync(cid)
        else:
            self._root("hub-down", cid)
            self._run_drops(cid, name)
        if not json.loads(self._folder(cid, name)["drops"]):
            with contextlib.suppress(SandboxError, OSError, ValueError, KeyError):  # what the model wrote since then is still to be reviewed
                self.reviews.note(cid, folder)

    def _run_drops(self, cid, name):
        folder = self._folder(cid, name)
        drops = json.loads(folder["drops"])
        if drops:
            self._disk_up(cid, "changes")
            self._ask_root("review-drop", cid, name, stdin=json.dumps(drops).encode())
            self.store.set_drops(cid, name, [])

    def _shared_now(self, cid):
        """What is really mounted for this chat: {name: [mode, kind, path]}. None stands for a folder it can't tell,
        or one whose place was taken by another folder since."""
        hub, found = "%s/%s/shared/" % (HUBS, cid), {}
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as f:
            names = [line.split(" ")[4][len(hub):] for line in f if line.split(" ")[4].startswith(hub)]
        for name in names:
            try:
                with open("%s/%s/records/%s" % (HUBS, cid, name), encoding="utf-8") as f:
                    mode, kind, path, identity = json.load(f)
                if kind in ("linux", "chat"):
                    now = os.lstat(self._seen_at(kind, path))
                    if [now.st_dev, now.st_ino] != identity:
                        raise ValueError
                elif self._gone(kind, path):
                    raise ValueError
                elif identity:
                    place = self._seen_at(kind, path)
                    if place and os.lstat(place).st_ino != identity[1]:
                        raise ValueError
                found[name] = [mode, kind, path]
            except (OSError, ValueError):
                found[name] = None
        return found

    def _sync(self, cid):
        """Make what is shared match the list, whatever happened before. The container must be running."""
        result = {"stopped": [], "restarted": False, "problems": {}}
        folders = self.store.folders(cid)
        want = {f["name"]: [LEVELS[f["level"]], f["kind"], f["path"]] for f in folders}
        have = self._shared_now(cid)
        if any(f["level"] == "review" for f in folders):
            self._disk_up(cid, "changes")
        waiting = []  # subagents that look at the same layer. It can only be taken apart when nobody does
        for f in folders:  # changes that were applied or taken back
            if f["level"] == "review" and json.loads(f["drops"]) and (f["name"] not in have or self._let_go(cid, f["name"], waiting) and self._root("detach", cid, f["name"], busy_ok=True)):
                have.pop(f["name"], None)
                self._run_drops(cid, f["name"])
        for name in have:
            if have[name] != want.get(name):
                self._let_go(cid, name, waiting, stop=True)
                self._detach(cid, name, result)
        for name, (mode, kind, path) in want.items():
            if have.get(name) != want[name]:
                if self._gone(kind, path):
                    result["problems"][name] = GONE % (self.real_path(dict(kind=kind, path=path)), name)
                    continue
                try:
                    if kind == "windows" and paths.resolve(path).path != path:
                        raise SandboxError("this path now leads somewhere else")
                    other = kind == "linux" and paths.of_chat(path, self.settings.data)
                    if other:
                        self._disk_up(other[0], other[1])
                        if self._gone(kind, path):  # only now it can be seen
                            result["problems"][name] = GONE % (path, name)
                            continue
                    seen = 0
                    with contextlib.suppress(OSError, TypeError):
                        seen = os.lstat(self._seen_at(kind, path)).st_ino if kind == "windows" else 0
                    self._root("attach", cid, name, mode, kind, path, seen, timeout=3600 if mode == "review" else 180)
                except (SandboxError, paths.PathProblem) as e:
                    result["problems"][name] = "%s could not be shared as /shared/%s: %s" % (self.real_path(dict(kind=kind, path=path)), name, e)
        for child in dict.fromkeys(waiting):
            with self._lock(child):
                if self._status(child) == "running":
                    self._sync(child)
        return result

    def _let_go(self, cid, name, waiting, stop=False):
        """Take a folder of this chat away from its subagents for a moment. Returns False when one is using it, unless
        what uses it is to be stopped."""
        for child, _ in self._see_through(cid, name):
            with self._lock(child):
                if stop:
                    self._detach(child, name, {"stopped": [], "restarted": False})
                elif not self._root("detach", child, name, busy_ok=True):
                    return False
                waiting.append(child)
        return True

    def _detach(self, cid, name, result):
        if self._root("detach", cid, name, busy_ok=True):
            return
        stopped = set(result["stopped"])
        for root in (False, True):
            r = self._python(cid, inside.RELEASE, "/shared/" + name, root=root, check=False)
            stopped.update(s for s in r.stdout.decode(errors="replace").split("\n") if s)
        result["stopped"] = sorted(stopped)
        if self._root("detach", cid, name, busy_ok=True):
            return
        # Something still holds on to it. Stopping the container always lets go.
        self._docker("stop", "-t", "1", self.container(cid))
        if not self._root("detach", cid, name, busy_ok=True):
            raise SandboxError("The folder is in use outside the container. The container was stopped, so the model can't reach it.")
        self._docker("start", self.container(cid))
        result["restarted"] = True

    # ---------------------------------------------------------------- working inside the container

    def run(self, cid, command, cwd="/workspace", timeout=None, on_output=None, cancel=None):
        """Run a shell command. on_output(text) is called as output arrives; setting the cancel event stops it.
        If this is interrupted, or on_output raises, the command is stopped too.
        Returns {"exit_code", "output", "omitted", "timed_out", "cancelled", "container_stopped", "out_of_memory", "problems"}."""
        if "\0" in command or "\0" in cwd or not cwd.startswith("/"):
            raise SandboxError("That command or folder can't be used.")
        started = self.start(cid)
        timeout = self.settings.command_timeout if timeout is None else timeout
        mark, script = secrets.token_hex(12), None
        args = ["docker", "exec", "-e", "QUBANE_RUN=" + mark, "-w", cwd]
        if len(command.encode()) < 100000:
            args += [self.container(cid), "/bin/sh", "-c", inside.KEEP, "sh", "/bin/bash", "-c", command]
        else:  # too long for a command line
            script = command.encode()
            args += ["-i", self.container(cid), "/bin/sh", "-c", inside.KEEP, "sh", "/bin/bash", "-c", "IFS= read -r -d '' s; exec </dev/null; eval \"$s\""]
        with self.using(cid):
            before = self._told_of_memory(cid)
            result = self._follow(cid, args, script, mark, timeout, on_output, cancel)
            after = before and self._told_of_memory(cid)
        result["out_of_memory"] = self._ran_out(cid, before, after) if after and after["killed"] > before["killed"] else ""
        result["blocked"] = BLOCKED32 if BITS32 and not self.bits32(cid) and (result["exit_code"] == 159 or "Bad system call" in result["output"][-2000:]) else ""
        result["container_stopped"] = result["exit_code"] != 0 and self._status(cid) != "running"
        result["problems"] = started["problems"]
        return result

    def _ran_out(self, cid, before, after):
        memory = "%g GB" % round(self.limits(cid)[0] / 1024, 1)
        if after["limit"] is not None and after["limit"] == before["limit"]:
            return "This PC's Linux ran out of memory, so a program in the container was stopped. The container may use %s of the %g GB that Linux has." % (memory, round(machine()[0] / 1024, 1))
        return "The container reached its limit of %s of memory, so a program in it was stopped. The user can raise the limit in the chat's information, at the top of the chat." % memory

    def _follow(self, cid, args, script, mark, timeout, on_output, cancel):
        keep = Output(self.settings.max_output_chars)
        decoder = codecs.getincrementaldecoder("utf-8")("replace")

        def pass_on(text):
            keep.add(text)
            if on_output and text:
                on_output(text)

        try:
            proc = subprocess.Popen(args, stdin=subprocess.PIPE if script else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except OSError as e:
            raise SandboxError("Docker could not be asked: %s" % e)
        fd, stopper, limit, timed_out, cancelled = proc.stdout.fileno(), None, None, False, False
        with selectors.DefaultSelector() as sel:
            sel.register(fd, selectors.EVENT_READ)
            try:
                if script:
                    with contextlib.suppress(BrokenPipeError):
                        proc.stdin.write(script)
                        proc.stdin.close()
                end = time.monotonic() + timeout
                while True:  # until the output ends, which it does soon after the command
                    if sel.select(0.2):
                        data = os.read(fd, 65536)
                        if not data:
                            break
                        pass_on(decoder.decode(data))
                    now = time.monotonic()
                    if stopper is not None:
                        # Stopping happens beside this loop: Docker answers nothing else while output piles up.
                        if not stopper.is_alive():
                            stopped, stopper = stopper.stopped, None
                            limit = now + (5 if stopped else 30)
                            timed_out, cancelled = timed_out and stopped, cancelled and stopped
                    elif limit is not None:
                        if now > limit:
                            break
                    elif now > end or cancel is not None and cancel.is_set():
                        cancelled = cancel is not None and cancel.is_set()
                        timed_out = not cancelled
                        stopper = Stopper(self, cid, mark, only_running=True)
                if stopper is not None:
                    stopper.join()
                    timed_out, cancelled = timed_out and stopper.stopped, cancelled and stopper.stopped
                pass_on(decoder.decode(b"", final=True))
                try:
                    proc.wait(5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            except BaseException:  # also Ctrl+C: never leave the command running with nobody watching
                stopper = Stopper(self, cid, mark)
                while stopper.is_alive():
                    if sel.select(0.1) and not os.read(fd, 1 << 20):
                        stopper.join()
                proc.kill()
                raise
            finally:
                proc.stdout.close()
                code = proc.wait()
        return {"exit_code": code, "output": keep.text(), "omitted": keep.omitted, "timed_out": timed_out, "cancelled": cancelled}

    def _stop_run(self, cid, mark, root=False, only_running=False):
        """Returns False when the command had already finished (only looked at with only_running)."""
        r = self._python(cid, inside.STOP_RUN, mark, *(["running"] if only_running else []), root=root, check=False, timeout=20)
        return b"already finished" not in r.stdout

    def end_left(self, cid, began):
        """End commands that go on since Qubane crashed, from before this one began (as CLOCK_BOOTTIME has it): nobody hears of them any more, and the page says that they were stopped."""
        with self._lock(cid + ".busy", wait=False) as free:  # else "qubane run" in a terminal may be using it
            if free and self._status(cid) == "running":
                for root in (False, True):
                    for mark in self._python(cid, inside.RUNNING, began, root=root, check=False, timeout=20).stdout.decode(errors="replace").split():
                        if re.fullmatch("[0-9a-f]{24}", mark):
                            self._stop_run(cid, mark, root=root)

    def read_file(self, cid, path, most_mb=None):
        """The bytes of a file in the container. One above max_file_mb is refused, never cut short."""
        self.start(cid)
        most = (most_mb or self.settings.max_file_mb) * 1048576
        r = self._python(cid, inside.READ, path, most, cwd="/workspace", check=False, most=most + 100)
        if r.returncode:
            raise SandboxError(r.stderr.decode(errors="replace").strip() or "%s could not be read." % path)
        size, _, data = r.stdout.partition(b"\n")
        if int(size) > len(data):
            raise SandboxError("%s is %.1f MB, too large to read at once. Read it in parts." % (path, int(size) / 1048576))
        return data

    def read_lines(self, cid, path, first, count):
        """Some lines of a large text file. Returns (lines, how many there are, or None when it goes on after them)."""
        self.start(cid)
        r = self._python(cid, inside.READ_LINES, path, first, count, cwd="/workspace", check=False, most=30 << 20)
        try:
            if r.returncode:
                raise ValueError
            return tuple(json.loads(r.stdout))
        except (ValueError, TypeError):
            raise SandboxError(r.stderr.decode(errors="replace").strip()[-300:] or "%s could not be read." % path)

    def read_folder(self, cid, path, most_mb=5):
        """All files in a folder of the container: {path: (bytes, can it be run)}."""
        self.start(cid)
        r = self._python(cid, inside.READ_FOLDER, path, most_mb << 20, cwd="/workspace", check=False, most=most_mb * 2 << 20)
        try:
            if r.returncode:
                raise ValueError
            return {str(p): (base64.b64decode(d), bool(runs)) for p, (d, runs) in json.loads(r.stdout).items()}
        except (ValueError, TypeError, AttributeError):
            raise SandboxError(r.stderr.decode(errors="replace").strip()[-300:] or "%s could not be read." % path)

    def write_file(self, cid, path, data):
        """Create or replace a file in the container. If anything goes wrong, the old file stays as it was."""
        self.start(cid)
        r = self._python(cid, inside.WRITE, path, len(data), cwd="/workspace", stdin=data, check=False)
        if r.returncode:
            raise SandboxError(r.stderr.decode(errors="replace").strip() or "%s could not be written." % path)

    def write_new(self, cid, folder, name, data):
        """A new file, called "name (2)" and so on when there is one with that name already. Returns its path."""
        self.start(cid)
        start, dot, end = name.rpartition(".")
        r = self._exec(cid, "/bin/sh", "-c", 'mkdir -p "$1" && cd "$1" && n="$2$3"; i=2; while ! (set -C; : > "$n") 2>/dev/null; do [ -e "$n" ] && [ $i -lt 1000 ] || exit 1; n="$2 ($i)$3"; i=$((i+1)); done; printf %s "$n"', "sh", folder, start if start else end, dot + end if start else "", check=False)
        if r.returncode:
            raise SandboxError("%s could not be saved: %s" % (name, r.stderr.decode(errors="replace").strip()[-200:] or "the workspace may be full"))
        path = "%s/%s" % (folder, r.stdout.decode("utf-8", "replace"))
        self.write_file(cid, path, data)
        return path

    def install_packages(self, cid, names, cancel=None):
        """Install system packages as root inside the container. Returns the installer's output."""
        names = [n.strip() for n in names if n.strip()]
        bad = [n for n in names if not re.fullmatch(r"[a-z0-9][a-z0-9+.-]+(:i386)?", n)]
        if bad or not names:
            raise SandboxError("Not a package name: %s" % (", ".join(bad) or "(none given)"))
        more = any(n.endswith(":i386") for n in names)
        if more and not self.bits32(cid):
            raise SandboxError("32-bit programs are blocked in this container, so their packages would be of no use. The user can allow them in the chat's information, at the top of the chat.")
        self.start(cid)
        mark = secrets.token_hex(12)
        with self._lock(cid + ".install"), self._lock(cid + ".busy", shared=True):
            used, limit = self.usage(cid)["system_packages_mb"], self.settings.system_packages_mb
            if used > limit:
                raise SandboxError("This chat already has %d MB of extra system packages (the limit is %d MB)." % (used, limit))
            done = threading.Event()

            def watch():
                while not done.wait(0.3):
                    if cancel.is_set():
                        with contextlib.suppress(Exception):
                            self._stop_run(cid, mark, root=True)
                        return
            if cancel is not None:
                threading.Thread(target=watch, daemon=True).start()
            try:
                r = self._exec(cid, "/bin/sh", "-c",  # the first step finishes an install that was interrupted
                               'dpkg --configure -a && ' + "dpkg --add-architecture i386 && " * more + 'apt-get update -qq && apt-get install -y -qq --no-install-recommends -- "$@" && '
                               'apt-get clean && ' + THERE + ' && echo qubane-installed', "sh", *names,
                               root=True, env=("DEBIAN_FRONTEND=noninteractive", "QUBANE_RUN=" + mark), check=False, timeout=900)
            except BaseException:
                with contextlib.suppress(Exception):
                    self._stop_run(cid, mark, root=True)
                raise
            finally:
                done.set()
                self.store.update(cid, system="changed")  # also after an install that broke off
            self.store.update(cid, used=time.time())
        text = (r.stdout + r.stderr).decode(errors="replace").strip()
        if cancel is not None and cancel.is_set():
            raise SandboxError("Installing was stopped.")
        if r.returncode or "qubane-installed" not in text:
            raise SandboxError("The packages could not be installed: " + text[-1500:])
        self.store.update(cid, packages=json.dumps(sorted(set(json.loads(self.chat(cid)["packages"] or "[]")) | set(names))))
        self._keep_soon(cid)
        return text.replace("qubane-installed", "").strip()


class Stopper(threading.Thread):
    """Stops a command. Afterwards, stopped is False when the command had already finished by itself."""

    def __init__(self, box, *args, **options):
        super().__init__(daemon=True)
        self.box, self.args, self.options, self.stopped = box, args, options, True
        self.start()

    def run(self):
        with contextlib.suppress(Exception):
            self.stopped = self.box._stop_run(*self.args, **self.options)


class Output:
    """Keeps the start and the end of long output, and counts what was left out between them."""

    def __init__(self, limit):
        self.half, self.head, self.tail, self.omitted = max(1, limit // 2), "", "", 0

    def add(self, text):
        room = self.half - len(self.head)
        self.head += text[:room]
        self.tail += text[room:]
        if len(self.tail) > self.half:
            self.omitted += len(self.tail) - self.half
            self.tail = self.tail[-self.half:]

    def text(self):
        middle = "\n[... %d characters left out ...]\n" % self.omitted if self.omitted else ""
        return self.head + middle + self.tail
