"""The containers of chats without Docker, for fake_docker.py: real folders, and real commands that see only those.

Each container is a view of its own on this computer, made with "unshare" from util-linux: the programs in /usr, read-only, the folders
that Qubane gives it (/workspace, /home/agent, /tmp, /shared and so on), and only its own processes. So a command finds everything at
its usual place, and "rm -rf /" does no harm outside. It's no protection against somebody who wants to get out, and the network is that
of this computer: a web app in a chat takes the port here, and "internet off" is only remembered.

Qubane's helper for root (qubane-helper) does its own work with shared folders and their changes. Only its disks are plain folders here.
All of that needs a program that may mount things: see apart()."""

import importlib.machinery
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CAPS = "-all,+chown,+dac_override,+fowner,+fsetid,+kill,+setgid,+setuid"  # as in sandbox.py
ENV = {"HOME": "/home/agent", "NPM_CONFIG_PREFIX": "/home/agent/.npm-global", "PIP_BREAK_SYSTEM_PACKAGES": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1", "LANG": "C.UTF-8", "HOSTNAME": "qubane"}  # image/Dockerfile
PACKAGES = """#!/bin/sh
# There is nothing to install here, but Qubane has to think so.
case "$1" in -s|--configure|update|clean) echo "ok" ;; *) shift; echo "Setting up $* (a stand-in, nothing was installed)" ;; esac
"""
SETUP = r"""
set -e
r=$1; shift
mount -t tmpfs -o mode=755 tmpfs "$r"
for d in usr bin sbin lib lib32 lib64 libx32 opt etc sys; do
    if [ -L "/$d" ]; then cp -P "/$d" "$r/$d"
    elif [ -d "/$d" ]; then mkdir "$r/$d"; mount --bind "/$d" "$r/$d" 2>/dev/null || mount --rbind "/$d" "$r/$d"; mount -o remount,bind,ro "$r/$d" || true; fi
done
names=$(readlink -f /etc/resolv.conf || true)
case "$names" in /run/*) mkdir -p "$r${names%/*}"; cp "$names" "$r$names" ;; esac
mkdir -p "$r/proc" "$r/dev/pts" "$r/dev/shm" "$r/run" "$r/tmp" "$r/var/tmp"
mount -t proc proc "$r/proc"
for d in null zero full random urandom tty; do touch "$r/dev/$d"; mount --bind "/dev/$d" "$r/dev/$d"; done
ln -s /proc/self/fd "$r/dev/fd"; ln -s fd/0 "$r/dev/stdin"; ln -s fd/1 "$r/dev/stdout"; ln -s fd/2 "$r/dev/stderr"
mount -t devpts -o newinstance,ptmxmode=0666 devpts "$r/dev/pts" && ln -s pts/ptmx "$r/dev/ptmx"
mount -t tmpfs tmpfs "$r/dev/shm"
if [ -d "$r/usr/local/sbin" ]; then
    mount -t tmpfs -o mode=755 tmpfs "$r/usr/local/sbin"
    for p in apt-get dpkg; do cp "$PACKAGES" "$r/usr/local/sbin/$p"; done
fi
while [ $# -gt 0 ]; do
    mkdir -p "$r$2"
    mount --rbind "$1" "$r$2"
    [ "$3" = rw ] || mount -o remount,bind,ro "$r$2"
    shift 3
done
hostname qubane 2>/dev/null || true
cd "$r"; mkdir .old; pivot_root . .old; cd /; umount -l /.old; rmdir /.old
echo ready
exec 1>&- 2>&-
exec /usr/bin/env -i /bin/bash -c 'read -r _'
"""  # the last one lasts as long as this process holds its input


def apart():
    """Go on in a place where this process may mount things without anybody else seeing it. Doesn't come back from that the first time."""
    if os.environ.get("QUBANE_WORLD") == str(os.getpid()):
        del os.environ["QUBANE_WORLD"]
        return
    how = ["unshare", "--mount"] if os.getuid() == 0 else ["unshare", "--user", "--map-root-user", "--mount"]
    if not shutil.which("unshare") or subprocess.run([*how, "true"], stderr=subprocess.DEVNULL).returncode:
        sys.exit("This system doesn't let a program have mounts of its own, which the stand-in for containers needs. Start it with sudo.\n"
                 "On Ubuntu 24.04 and newer, this allows it until the next start: sudo sysctl kernel.apparmor_restrict_unprivileged_userns=0")
    os.environ["QUBANE_WORLD"] = str(os.getpid())
    os.execvp(how[0], [*how, sys.executable, *sys.argv])


def let_go(*folders):
    """Undo what is still mounted in these folders, so that they can be deleted."""
    with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as f:
        places = [line.split(" ")[4].encode("utf-8", "surrogateescape").decode("unicode_escape") if "\\" in line.split(" ")[4] else line.split(" ")[4] for line in f]
    for place in reversed([p for p in places if p.startswith(tuple(f + "/" for f in folders))]):
        subprocess.run(["umount", "-l", place], stderr=subprocess.DEVNULL)


class Box:
    """What runs of one container."""

    def __init__(self, process, pid):
        self.process, self.pid = process, pid

    @property
    def ended(self):
        return "" if self.process.poll() is None else "It ended."

    def stop(self):
        try:
            os.kill(self.pid, signal.SIGKILL)  # the first process in there: all others end with it
        except OSError:
            pass
        self.process.stdin.close()
        self.process.wait()


class Boxes:
    def __init__(self, folder, scripts, data):
        """scripts: the folder of the stand-in scripts, which come first in PATH."""
        self.folder, self.hubs = os.path.join(folder, "boxes"), os.path.join(folder, "hubs")
        os.makedirs(self.folder, exist_ok=True)
        conf, self.packages = os.path.join(folder, "qubane.json"), os.path.join(folder, "packages.sh")
        with open(conf, "w") as f:
            json.dump({"uid": os.getuid(), "gid": os.getgid(), "data": data, "hubs": self.hubs, "locks": os.path.join(folder, "locks")}, f)
        with open(self.packages, "w") as f:
            f.write(PACKAGES)
        os.chmod(self.packages, 0o755)
        with open(os.path.join(scripts, "sudo"), "w") as f:  # sudo -n qubane-helper command ...
            f.write("#!%s -IS\nimport sys\nsys.path.insert(0, %r)\nfrom fake_box import helper\nhelper(%r, sys.argv[3:])\n" % (sys.executable, os.path.dirname(os.path.abspath(__file__)), conf))
        os.chmod(f.name, 0o755)

    def start(self, c):
        root = os.path.join(self.folder, c["Name"])
        os.makedirs(root, exist_ok=True)
        words = [w for source, target, closed in c["mounts"] for w in (source, target, "ro" if closed else "rw")]
        p = subprocess.Popen(["unshare", "--mount", "--pid", "--uts", "--fork", "--kill-child", "--propagation", "slave", "/bin/bash", "-c", SETUP, "bash", root, *words],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=dict(os.environ, PATH="/usr/sbin:/usr/bin:/sbin:/bin", PACKAGES=self.packages))
        if p.stdout.readline() != b"ready\n":
            p.stdin.close()
            raise OSError("a container could not be made: " + p.stderr.read().decode(errors="replace")[-500:])
        with open("/proc/%d/task/%d/children" % (p.pid, p.pid)) as f:
            return Box(p, int(f.read().split()[0]))

    def inside(self, c, command, env, cwd):
        """The words that run a command, once it's in the container: fake_docker's client gets it there."""
        go = 'cd "$1" 2>/dev/null || { echo "OCI runtime exec failed: exec failed: unable to start container process: chdir to cwd (\\"$1\\") set in config.json failed: no such file or directory" >&2; exit 126; }; shift; exec "$@"'
        return ["/usr/bin/env", "-i", *("%s=%s" % v for v in dict(ENV, **env).items()),
                "/usr/bin/setpriv", "--bounding-set", CAPS, "--inh-caps", "-all", "--no-new-privs", "/bin/sh", "-c", go, "sh", cwd, *command]


def helper(conf, words):
    """Qubane's own helper, with folders instead of disks, and without a firewall."""
    with open(conf, encoding="utf-8") as f:
        settings = json.load(f)
    loader = importlib.machinery.SourceFileLoader("qubane_helper", os.path.join(HERE, "qubane-helper"))
    h = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    sys.dont_write_bytecode = True
    loader.exec_module(h)
    h.CONF = conf
    h.RUN, h.LOCKS, h.NET, h.network_up = settings["hubs"], settings["locks"], "/nonexistent", lambda extra: None

    def disk_up(chat, which, megabytes):
        image, where = chat.disk(which)
        chat.mine(chat.dir)
        with open(image, "ab") as f:  # takes no space. Qubane looks whether it's there, and how large it is
            f.truncate(max(f.tell(), int(megabytes) << 20))
        os.makedirs(where, exist_ok=True)
        if not h.mounted(where):
            h.call("mount", "--bind", where, where)
            h.call("mount", "--make-private", where)
        for name, mode in h.DISKS[which]:
            if not os.path.isdir(os.path.join(where, name)):
                chat.mine(os.path.join(where, name), mode)

    def disk_delete(chat, which):
        image, where = chat.disk(which)
        chat.disk_down(which)
        shutil.rmtree(where, ignore_errors=True)
        if os.path.exists(image):
            os.remove(image)
    h.CHAT_COMMANDS.update({"disk-up": (disk_up, 2), "disk-delete": (disk_delete, 1)})
    try:
        h.main(words)
    except h.Problem as e:
        print(e, file=sys.stderr)
        sys.exit(e.code)
    except (OSError, ValueError) as e:
        sys.exit("%s: %s" % (type(e).__name__, e))
