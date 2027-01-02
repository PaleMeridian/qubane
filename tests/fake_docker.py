"""A stand-in for the command "docker", for what Qubane runs in containers: the programs behind the connections Claude Code and
Antigravity (fake_claude_code.py, fake_agy.py), and with fake_box.py the containers of chats.

Qubane doesn't know about it. It starts "docker" as always, and gets a small script from the folder .bin, which has to come first in
PATH. The script passes its words and its input and output to this process, which plays Docker."""

import array
import contextlib
import json
import os
import re
import secrets
import signal
import socket
import sys
import threading
import time

NETWORK = {"Id": "f" * 64, "Name": "qubane", "Driver": "bridge", "EnableIPv6": False, "Options": {"com.docker.network.bridge.name": "qubane0", "com.docker.network.bridge.enable_icc": "false"}}
VALUES = {"--name", "--label", "-l", "--network", "--dns", "--user", "-u", "--tmpfs", "--mount", "-v", "--env", "-e", "-w", "--cap-add", "--cap-drop", "--security-opt", "--cpus", "--memory", "--memory-swap",
          "--pids-limit", "--hostname", "--restart", "--log-driver", "--pull", "-t", "--filter", "-f", "--format", "--progress", "--build-arg", "--device", "--change", "--shm-size", "--tail", "--stop-timeout"}


def client(where, words):
    """What the script does: it hands over its input and output, and ends like the command in the container."""
    s = socket.socket(socket.AF_UNIX)
    try:
        s.connect(where)
    except OSError:
        sys.exit("failed to connect to the docker API at unix:///var/run/docker.sock; check if the path is correct and if the daemon is running: dial unix /var/run/docker.sock: connect: no such file or directory")
    raw = json.dumps({"words": words, "env": {k: os.environ[k] for k in re.findall(r"(?:^|\0)(?:-e|--env)\0(\w+)(?=\0)", "\0".join(words)) if k in os.environ}}).encode()
    s.sendmsg([len(raw).to_bytes(4, "big")], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [0, 1, 2]))])
    s.sendall(raw)
    answers = s.makefile()
    for line in answers:
        m = json.loads(line)
        if "exit" in m:
            os._exit(m["exit"])
        if "exec" in m:
            os.execvp(m["exec"][0], m["exec"])
        s.sendall(b"%d\n" % inside(m["pid"], m["run"], m["terminal"]))
    os._exit(137)  # the stand-in has ended


def inside(there, command, terminal):
    """Run a command in the container whose first process is there. Returns its exit code. (nsenter would do the same, but it stops
    itself when somebody stops the command, and Qubane does that before it ends one.)"""
    import fcntl
    import pty
    import select
    import termios
    import tty
    for fd in [os.open("/proc/%d/ns/%s" % (there, kind), os.O_RDONLY) for kind in ("pid", "uts", "mnt")]:
        os.setns(fd)
        os.close(fd)
    pid, there = pty.fork() if terminal else (os.fork(), None)
    if not pid:
        os.execvp(command[0], command)
    if not terminal:
        code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        return code if code >= 0 else 128 - code

    def fit(*_):
        with contextlib.suppress(OSError):
            fcntl.ioctl(there, termios.TIOCSWINSZ, fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8))
    signal.signal(signal.SIGWINCH, fit)
    fit()
    with contextlib.suppress(termios.error):
        tty.setraw(0)
    sources = [0, there]
    with contextlib.suppress(OSError):  # the program has ended
        while True:
            for fd in select.select(sources, [], [])[0]:
                data = os.read(fd, 65536)
                if not data and fd == there:
                    raise OSError
                if not data:
                    sources.remove(0)
                os.write(1 if fd == there else there, data)
    code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    return code if code >= 0 else 128 - code


class Streams:
    """The input and output of a command, and whether its container was removed meanwhile."""

    def __init__(self, fds, over):
        self.input, self.output, self.errors = (os.fdopen(fd, mode, 0) for fd, mode in zip(fds, ("rb", "wb", "wb")))
        self.over = over

    def say(self, text):
        with contextlib.suppress(OSError):
            self.output.write(text.encode())

    def complain(self, text):
        with contextlib.suppress(OSError):
            self.errors.write((text + "\n").encode())

    def close(self):
        for f in (self.input, self.output, self.errors):
            with contextlib.suppress(OSError):
                f.close()


class FakeDocker:
    def __init__(self, folder, programs=None, boxes=None):
        """programs: {name of its image without the tag: who plays it}, each with run(words, folder, streams, ports) and start(folder)."""
        self.folder, self.programs, self.boxes = folder, programs or {}, boxes
        self.lock, self.images, self.containers, self.calls = threading.RLock(), {}, {}, []
        self.trouble = ""     # "stopped", or "no download"
        self.switches = {"Docker isn't running": (lambda: self.wrong("stopped"), lambda: self.wrong("")), "images can't be downloaded": (lambda: self.wrong("no download"), lambda: self.wrong(""))}
        self.bin, where = os.path.join(folder, "bin"), os.path.join(folder, "docker.sock")
        os.makedirs(self.bin, exist_ok=True)
        with open(os.path.join(self.bin, "docker"), "w") as f:
            f.write("#!%s -ISE\n%s\nclient(%r, sys.argv[1:])\n" % (sys.executable, "import sys\nsys.path.insert(0, %r)\nfrom fake_docker import client" % os.path.dirname(os.path.abspath(__file__)), where))
        os.chmod(f.name, 0o755)
        with contextlib.suppress(OSError):
            os.remove(where)
        self.door = socket.socket(socket.AF_UNIX)
        self.door.bind(where)
        self.door.listen(64)
        threading.Thread(target=self._wait, daemon=True).start()

    def wrong(self, trouble):
        self.trouble = trouble

    def close(self):
        for name in list(self.containers):
            self._remove(name)
        self.door.close()

    def _wait(self):
        with contextlib.suppress(OSError):  # it was closed
            while True:
                threading.Thread(target=self._one, args=(self.door.accept()[0],), daemon=True).start()

    def _one(self, conn):
        with conn:
            head, sent, *_ = conn.recvmsg(4, socket.CMSG_SPACE(12))
            fds = array.array("i")
            for _, _, data in sent:
                fds.frombytes(data[:12])
            streams = Streams(fds, threading.Event())
            try:
                f = conn.makefile("rb")
                asked = json.loads(f.read(int.from_bytes(head, "big")))
                self.calls.append(asked["words"])
                del self.calls[:-500]
                try:
                    answer = self._do(asked["words"], streams, asked["env"], conn)
                except Exception as e:
                    streams.complain("Error response from daemon: %s: %s" % (type(e).__name__, e))
                    answer = {"exit": 1}
                if "exec" not in answer and "run" not in answer:
                    streams.close()  # before its end is told, or the last words could come after it
                conn.sendall(json.dumps({k: v for k, v in answer.items() if k != "then"}).encode() + b"\n")
                if "run" in answer:
                    code = int(f.readline() or 137)
                    answer["then"]()
                    conn.sendall(b'{"exit": %d}\n' % code)
            except (OSError, ValueError):
                pass
            finally:
                streams.close()

    # ---------------------------------------------------------------- the commands

    def _program(self, words):
        """Who plays what this is about, if it's one of the programs."""
        name = next((n for w in words for n in self.programs if re.fullmatch(re.escape(n) + r"(:\w+|-[\w-]+)?", w)), None)
        return name and self.programs[name]

    def _do(self, words, streams, env, conn):
        for c in list(self.containers.values()):  # a program can have ended by itself
            if c["State"]["Running"] and getattr(c["play"], "ended", ""):
                c["said"] = c["play"].ended
                self._stop(c)
        if self.trouble == "stopped":
            streams.complain("failed to connect to the docker API at unix:///var/run/docker.sock; check if the path is correct and if the daemon is running: dial unix /var/run/docker.sock: connect: no such file or directory")
            return {"exit": 1}
        do = getattr(self, "do_" + "_".join(words[:2 if words[0] in ("image", "container", "network") else 1]), None)
        if not do:
            streams.complain("The stand-in for Docker doesn't know: " + " ".join(words[:3]))
            return {"exit": 1}
        options, rest = {}, words[2 if words[0] in ("image", "container", "network") else 1:]
        flags = {"run": "-[it]+", "exec": "-[it]+", "rm": "-f", "rmi": "-f"}.get(words[0], "-f" if words[:2] in (["image", "prune"], ["network", "disconnect"]) else "-s")  # the same letters mean other things elsewhere
        while rest and rest[0].startswith("-"):
            name, eq, value = rest.pop(0).partition("=")
            if re.fullmatch(flags, name) or name not in VALUES:
                options.setdefault(name, []).append(value if eq else True)
            else:
                options.setdefault(name, []).append(value if eq else rest.pop(0))
        return do(options, rest, streams, env, conn) or {"exit": 0}

    def _missing(self, streams, what, name):
        streams.complain("Error response from daemon: No such %s: %s" % (what, name))
        return {"exit": 1}

    def _show(self, form, thing):
        """Fills in a template of Docker, as far as Qubane uses them."""
        def value(m):
            words = re.findall(r'"[^"]*"|\S+', m[1])
            out = thing
            for part in next(w for w in words if w.startswith(".")).strip(".").split("."):
                out = (out or {}).get(part)
            if words[0] == "index":
                out = (out or {}).get(words[2].strip('"'))
            return json.dumps(out) if words[0] == "json" else "" if out is None else str(out).lower() if isinstance(out, bool) else str(out)
        return re.sub(r"\{\{(.+?)\}\}", value, form)

    def do_image_inspect(self, options, rest, streams, env, conn):
        image = self.images.get(rest[0])
        if not image:
            return self._missing(streams, "image", rest[0])
        streams.say((self._show(options["-f"][0], image) if "-f" in options else json.dumps([image])) + "\n")

    def do_images(self, *_):
        return {"exit": 0}
    do_image_prune = do_images

    def do_rmi(self, options, rest, *_):
        for name in rest:
            self.images.pop(name, None)

    def do_build(self, options, rest, streams, env, conn):
        name = options["-t"][0]
        for n in range(1, 4):
            streams.say("#%d [%d/3] RUN something\n" % (n + 4, n))
            if self.trouble == "no download" or name.startswith("qubane-browser"):
                streams.complain("ERROR: failed to solve: python:3.14-slim: failed to resolve source metadata for docker.io/library/python:3.14-slim: dial tcp: lookup registry-1.docker.io: no such host"
                                 if self.trouble else "The browser isn't part of the stand-ins.")
                return {"exit": 1}
        self.images[name] = {"Id": "sha256:" + secrets.token_hex(32), "Config": {"Labels": self._labels(options)}}

    def do_commit(self, options, rest, *_):
        labels = dict(p.split("=", 1) for p in " ".join(options.get("--change", ())).replace("LABEL ", "").split())
        self.images[rest[1]] = {"Id": "sha256:" + secrets.token_hex(32), "Config": {"Labels": labels}}

    def _labels(self, options):
        return dict(v.partition("=")[::2] for v in options.get("--label", ()))

    def do_info(self, options, rest, streams, *_):
        streams.say("A stand-in for Docker\n")

    def do_network_inspect(self, options, rest, streams, *_):
        streams.say(json.dumps([NETWORK]))

    def do_network_create(self, *_):
        return {"exit": 0}

    def do_network_connect(self, options, rest, *_):
        self.containers[rest[1]]["NetworkSettings"]["Networks"][rest[0]] = {"NetworkID": NETWORK["Id"]}

    def do_network_disconnect(self, options, rest, *_):
        self.containers.get(rest[1], {"NetworkSettings": {"Networks": {}}})["NetworkSettings"]["Networks"].pop(rest[0], None)

    # -- containers

    def _make(self, options, rest, env):
        name = options.get("--name", ["c-" + secrets.token_hex(6)])[0]
        mounts = []
        for v in options.get("-v", ()):
            source, target, *how = v.split(":")
            mounts.append((source, target, "ro" in how))
        for v in options.get("--mount", ()):
            parts = dict(p.partition("=")[::2] for p in v.split(","))
            mounts.append((parts["src"], parts["dst"], "readonly" in parts))
        c = {"Id": secrets.token_hex(32), "Name": name, "Image": rest[0], "State": {"Running": False, "StartedAt": "", "Pid": 0}, "Config": {"Labels": self._labels(options)}, "HostConfig": self._limits(options), "SizeRw": 5 << 20, "command": rest[1:],
             "NetworkSettings": {"Networks": {n: {"NetworkID": NETWORK["Id"]} for n in options.get("--network", ())}}, "mounts": mounts, "env": self._env(options, env), "folder": next((s for s, t, _ in mounts if t == "/data"), None),
             "ports": {}, "over": threading.Event(), "said": "", "play": None}
        with self.lock:
            self.containers[name] = c
        return c

    @staticmethod
    def _env(options, env):
        out = {}
        for v in options.get("--env", []) + options.get("-e", []):
            name, eq, value = v.partition("=")
            out[name] = value if eq else env.get(name, "")
        return out

    def _start(self, c):
        if c["State"]["Running"]:
            return
        program = self._program([c["Image"]])
        c["over"].clear()
        c["State"].update(Running=True, StartedAt="%.9f" % time.time())
        if program:
            c["play"], c["said"] = program.start(c["folder"])
            c["State"]["Running"] = bool(c["play"])
        elif self.boxes:
            c["play"] = self.boxes.start(c)

    def _stop(self, c):
        c["over"].set()
        c["State"]["Running"] = False
        play, c["play"] = c["play"], None
        if play and hasattr(play, "stop"):
            play.stop()

    def _remove(self, name):
        c = self.containers.pop(name, None)
        if c:
            self._stop(c)
        return c

    @staticmethod
    def _limits(options):
        memory = options.get("--memory", ["0"])[0]
        return {"Memory": int(memory[:-1]) << 20 if memory.endswith("m") else int(memory), "NanoCpus": round(float(options.get("--cpus", ["0"])[0]) * 1e9)}

    def do_update(self, options, rest, streams, env, conn):
        self.containers[rest[0]]["HostConfig"] = self._limits(options)

    def do_create(self, options, rest, streams, env, conn):
        streams.say(self._make(options, rest, env)["Id"] + "\n")

    def do_start(self, options, rest, streams, env, conn):
        for name in rest:
            if name not in self.containers:
                return self._missing(streams, "container", name)
            self._start(self.containers[name])

    def do_stop(self, options, rest, streams, env, conn):
        for name in rest:
            if name not in self.containers:
                return self._missing(streams, "container", name)
            self._stop(self.containers[name])

    def do_restart(self, options, rest, *more):
        return self.do_stop(options, rest, *more) or self.do_start(options, rest, *more)

    def do_rm(self, options, rest, streams, env, conn):
        missing = [name for name in rest if not self._remove(name)]
        if missing:
            return self._missing(streams, "container", missing[0])

    def do_ps(self, options, rest, streams, env, conn):
        for label in (f.partition("=")[2].partition("=") for f in options.get("--filter", ()) if f.startswith("label=")):
            for name, c in list(self.containers.items()):
                have = c["Config"]["Labels"].get(label[0])
                if have is not None and label[2] in ("", have) and ("-aq" in options or "-a" in options or c["State"]["Running"]):
                    streams.say((name if "--format" in options else c["Id"][:12]) + "\n")

    def do_container_inspect(self, options, rest, streams, env, conn):
        c = self.containers.get(rest[0])
        if not c:
            return self._missing(streams, "container", rest[0])
        streams.say(self._show(options["-f"][0], c) + "\n")

    def do_logs(self, options, rest, streams, env, conn):
        streams.complain(self.containers[rest[0]]["said"] if rest[0] in self.containers else "No such container")

    def do_run(self, options, rest, streams, env, conn):
        c, program = self._make(options, rest, env), self._program([rest[0]])
        if "-d" in options:
            self._start(c)
            streams.say(c["Id"] + "\n")
            return {"exit": 0}
        c["State"]["Running"] = True
        if program:
            streams.over = c["over"]
            try:
                return {"exit": program.run(c["command"], c["folder"], streams, c["ports"])}
            finally:
                self._gone(c)
        if not self.boxes:
            streams.complain("There are no containers for chats here.")
            return {"exit": 125}
        c["State"]["Running"] = False
        self._start(c)
        return {"run": self.boxes.inside(c, c["command"], c["env"], "/"), "pid": c["play"].pid, "terminal": False, "then": lambda: self._gone(c)}

    def _gone(self, c):
        if self.containers.get(c["Name"]) is c:
            self._remove(c["Name"])

    def do_exec(self, options, rest, streams, env, conn):
        c = self.containers.get(rest[0])
        if not c:
            return self._missing(streams, "container", rest[0])
        if not c["State"]["Running"]:
            streams.complain("Error response from daemon: container %s is not running" % c["Id"])
            return {"exit": 1}
        program = self._program([c["Image"]])
        if program:
            if rest[1] == "python":  # Qubane passes on what comes from the sign-in page. The port in the container is another one out here
                return {"exec": [sys.executable, "-c", rest[3], str(c["ports"].get(int(rest[4]), 1))]}
            streams.over = c["over"]
            return {"exit": program.run(rest[1:], c["folder"], streams, c["ports"])}
        words = self.boxes.inside(c, rest[1:], dict(c["env"], **self._env(options, env)), options.get("-w", ["/"])[0])
        return {"run": words, "pid": c["play"].pid, "terminal": any("t" in name for name in options if re.fullmatch("-[it]+", name)), "then": lambda: None}

