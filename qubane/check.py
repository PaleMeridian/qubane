"""qubane check: proves on this PC that the limits hold, using temporary chats.

Every "blocked" is only shown after the same connection worked from an ordinary container or from
WSL, because an address where nothing answers would look blocked too."""

import os
import platform
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time

from .browser import Browsers, Taken
from .sandbox import SandboxError

TRY = "import socket,sys\nfor t in sys.argv[1:]:\n h,p=t.rsplit(':',1)\n try: socket.create_connection((h,int(p)),2).close(); print(t)\n except OSError: pass"
# A 32-bit system call (getpid). Such calls could open a channel to Windows that the firewall doesn't see.
CALL_32BIT = ("import ctypes,mmap; m=mmap.mmap(-1,4096,prot=7); m.write(bytes.fromhex('b814000000cd80c3')); "
              "print(ctypes.CFUNCTYPE(ctypes.c_int)(ctypes.addressof(ctypes.c_char.from_buffer(m)))())")
WINDOWS_ADDRESSES = ("Get-NetIPConfiguration | Where-Object {$_.IPv4DefaultGateway} | ForEach-Object "
                     "{$_.IPv4DefaultGateway.NextHop; $_.IPv4Address.IPAddress}")


def powershell(command):
    for name in ("powershell.exe", "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"):
        try:
            r = subprocess.run([name, "-NoProfile", "-NonInteractive", "-Command", command], stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=60)
            return r.stdout.decode(errors="replace").replace("\r", "").strip() if r.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            pass
    return ""


class Check:
    def __init__(self, box):
        self.box, self.counts = box, {"PASS": 0, "FAIL": 0, "SKIP": 0}
        self.cid, self.second = box.create("Self-check"), box.create("Self-check 2")
        self.neighbour = "qubane-check-neighbour"

    def show(self, ok, text, detail=""):
        word = "SKIP" if ok is None else "PASS" if ok else "FAIL"
        self.counts[word] += 1
        print("  %s  %s" % (word, text), flush=True)
        if not ok and detail:
            print("        " + "\n        ".join(str(detail).strip().splitlines()[:5]))

    def run(self, command, cid=None):
        return self.box.run(cid or self.cid, command)["output"].strip()

    def reach(self, targets):
        """Which of these host:port targets answer from inside the chat."""
        return set(self.run("/usr/bin/python3 -c \"%s\" %s" % (TRY, " ".join(targets))).split()) if targets else set()

    # ----------------------------------------------------------------

    def container(self):
        print("Container")
        started = self.box.start(self.cid)
        self.show(started["new_container"] and not started["problems"], "starts", started)
        out = self.run("id -u; python3 --version; node --version; git --version; rg --version | head -1; npm --version")
        self.show(len(out.splitlines()) == 6 and out.startswith(str(os.getuid())), "runs as a normal user, with Python, Node, git and ripgrep", out)
        out = self.run("find / -xdev \\( -path /proc -o -path /sys -o -path /dev \\) -prune -o -type d -writable -print 2>/dev/null")
        own = {"/workspace", "/home/agent", "/tmp", "/var/tmp", "/archive", "/run/lock"}  # the last is a 1 MB memory disk
        self.show(set(out.split("\n")) <= own and "/workspace" in out, "can only write to the chat's own disks", out)
        out = self.run("test -e /var/run/docker.sock -o -e /mnt/c && echo seen; ls /home")
        self.show(out == "agent", "sees neither Docker, your home folder nor C:", out)
        if platform.machine() == "x86_64":
            out = self.run("/usr/bin/python3 -c \"%s\" 2>&1 || echo blocked" % CALL_32BIT)
            self.show("blocked" in out, "32-bit programs are blocked", out)

    def network(self):
        print("Network")
        docker, network = self.box._docker, self.box.settings.network
        out = self.run("curl -sS -o /dev/null -m 15 -w '%{http_code}' https://example.com/ 2>&1")
        self.show(out == "200", "the internet works", out + "\nIf your network or VPN blocks 1.1.1.1 and 8.8.8.8, set \"dns\" in settings.json to a public one that it allows.")
        with socket.create_server(("0.0.0.0", 0)) as listener:
            threading.Thread(target=accept_all, args=(listener,), daemon=True).start()
            port = listener.getsockname()[1]
            docker("rm", "-f", self.neighbour, check=False)
            docker("run", "-d", "--name", self.neighbour, "-p", "8000", self.box.settings.image, "python3", "-m", "http.server", "8000", "-d", "/tmp")
            published = docker("port", self.neighbour, "8000").stdout.decode().split()[0].rsplit(":", 1)[1]
            inspect = lambda what, thing: docker("inspect", "-f", what, thing).stdout.decode().strip()
            direct = inspect("{{.NetworkSettings.Networks.bridge.IPAddress}}", self.neighbour)
            here = inspect("{{(index .IPAM.Config 0).Gateway}}", network)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:  # nothing is sent
                s.connect(("1.1.1.1", 53))
                mine = s.getsockname()[0]
            targets = {"WSL itself": "%s:%d" % (mine, port), "another container": "%s:8000" % direct,
                       "a container's published port": "%s:%s" % (here, published)}
            # What answers on your real network? Windows, your router, and whatever they point to.
            homes = set(re.findall(r"^\d+\.\d+\.\d+\.\d+$", powershell(WINDOWS_ADDRESSES), re.M))
            with open("/proc/net/route") as f:
                homes |= {socket.inet_ntoa(bytes.fromhex(l.split()[2])[::-1]) for l in f if l.split()[1] == "00000000"}
            home = ["%s:%d" % (h, p) for h in sorted(homes) for p in (80, 443, 53, 135, 139, 445, 5357, 7680, 8080)]
            for attempt in range(10):
                control = docker("run", "--rm", self.box.settings.image, "python3", "-c", TRY, *targets.values(), *(home if attempt == 0 else []))
                seen = set(control.stdout.decode().split()) | (seen if attempt else set())
                if set(targets.values()) <= seen:
                    break
                time.sleep(1)
            reached = self.reach(sorted(seen))
            for what, target in targets.items():
                if target in seen:
                    self.show(target not in reached, "%s is blocked" % what)
                else:
                    self.show(None, "%s: could not be tested, because ordinary containers can't reach it either" % what)
            home = [t for t in home if t in seen]
            if home:
                self.show(not reached & set(home), "Windows and your home network are blocked (tried %s)" % ", ".join(home[:4]), reached)
            else:
                self.show(None, "Windows and your home network: not tested, because nothing there answered an ordinary container")
        self.box.start(self.second)
        docker("exec", "-d", self.box.container(self.second), "python3", "-m", "http.server", "8001")
        address = inspect("{{(index .NetworkSettings.Networks \"%s\").IPAddress}}" % network, self.box.container(self.second))
        for _ in range(20):
            if docker("exec", self.box.container(self.second), "python3", "-c", TRY, "%s:8001" % address, check=False).stdout.strip():  # from in there: Docker may have a network that this program isn't in
                self.show(not self.reach(["%s:8001" % address]), "chats can't reach each other")
                break
            time.sleep(0.25)
        else:
            self.show(None, "chats reaching each other: could not be tested")

    def folder(self, label, given, real):
        """given is the path as you would type it, real is the same folder as WSL sees it."""
        box, cid, file = self.box, self.cid, os.path.join(real, "file.txt")
        read = lambda: open(file, encoding="utf-8").read().strip()  # noqa: SIM115
        name = box.add_folder(cid, given, confirmed=True)["name"]
        where = "/shared/%s/file.txt" % name
        self.show(self.run("cat " + where) == "original", "%s appears in the running container" % label)
        self.run("echo changed > %s; rm -f %s" % (where, where))
        box._docker("exec", "-u", "0", box.container(cid), "sh", "-c", "mount -o remount,bind,rw /shared/%s; echo root > %s" % (name, where), check=False)
        self.show(os.path.exists(file) and read() == "original", "%s: read-only blocks changes, even for root" % label)
        box.set_level(cid, name, "write")
        self.run("echo changed > " + where)
        self.show(read() == "changed", "%s: switching it to write works" % label)
        box._docker("exec", "-d", "-w", "/shared/" + name, box.container(cid), "sleep", "3600")
        result = box.remove_folder(cid, name)
        self.show(self.run("ls /shared") == "" and "sleep" in result["stopped"], "%s: removing it works while a program is using it" % label, result)
        name = box.add_folder(cid, given, "review", confirmed=True)["name"]
        self.run("cd /shared/%s; echo reviewed > file.txt; echo new > new.txt" % name)
        untouched = read() == "changed" and not os.path.exists(os.path.join(real, "new.txt"))
        found = box.review(cid, name)
        wrong = [w for w in box.review_finish(cid, name, found["token"], [c["id"] for c in found["changes"]], True).values() if w]
        self.show(untouched and not wrong and read() == "reviewed" and os.path.exists(os.path.join(real, "new.txt")), "%s: with review, changes arrive only when they're approved" % label, wrong or found["changes"])
        if os.path.isdir(box._dir(cid, "changes", name, "base")):
            self.show(None, "%s: with review, Claude works on a copy here, so sharing a large folder takes a while" % label)
        box.remove_folder(cid, name, confirmed=True)
        os.unlink(os.path.join(real, "new.txt"))
        with open(file, "w", encoding="utf-8") as f:
            f.write("changed")
        name = box.add_folder(cid, given, "write", confirmed=True)["name"]
        other = real + " renamed"
        try:
            os.rename(real, other)
        except OSError as e:
            self.show(None, "%s that is renamed: not tested, because it could not be renamed here (%s)" % (label, e))
        else:
            try:
                self.run("echo lost > /shared/%s/lost" % name)
                self.show(self.run("ls /shared") == "" and not os.path.exists(os.path.join(other, "lost")), "%s: once it's renamed or deleted, the chat can't reach it" % label)
                os.mkdir(real)  # another folder takes its place at once
                self.run("true")
                os.rmdir(real)
                os.rename(other, real)
                self.show(self.run("cat /shared/%s/file.txt" % name) == "changed", "%s: it's back when it has its old name again" % label)
                os.rename(real, other)
                os.mkdir(real)
                if self.run("ls -A /shared/%s" % name) != "":
                    self.show(None, "%s: another folder that takes its name at once isn't noticed on this PC" % label)
            finally:
                if os.path.isdir(other):
                    if os.path.isdir(real):
                        os.rmdir(real)
                    os.rename(other, real)
        box.remove_folder(cid, name)

    def folders(self):
        print("Shared folders")
        live = tempfile.mkdtemp(prefix="qubane-check-", dir=os.path.expanduser("~"))
        try:
            with open(os.path.join(live, "file.txt"), "w", encoding="utf-8") as f:
                f.write("original")
            self.folder("a WSL folder", live, live)
        finally:
            shutil.rmtree(live, ignore_errors=True)
        made = powershell('$p = Join-Path ([IO.Path]::GetTempPath()) ("qubane check " + [guid]::NewGuid().ToString("N").Substring(0,8)); '
                          'New-Item -ItemType Directory -Path $p | Out-Null; [IO.File]::WriteAllText((Join-Path $p "file.txt"), "original"); (Get-Item $p).FullName')
        real = subprocess.run(["wslpath", "-u", made], capture_output=True, text=True).stdout.strip() if made and shutil.which("wslpath") else ""
        if real and os.path.exists(os.path.join(real, "file.txt")):
            try:
                self.folder("a Windows folder", made, real)
            finally:
                for name in ("file.txt",):
                    if os.path.exists(os.path.join(real, name)):
                        os.remove(os.path.join(real, name))
                os.rmdir(real)
        else:
            self.show(None, "a Windows folder: not tested, because PowerShell could not be started from WSL")

    def disk(self):
        print("Disk")
        for which, place, second, label in (("workspace", "/workspace", "/home/agent", "workspace and home folder together"), ("temp", "/tmp", "/var/tmp", "temporary files")):
            size = getattr(self.box.settings, which + "_mb")
            self.run("fallocate -l $(( $(df -m --output=avail %s | tail -1) - 50 ))M %s/big; dd if=/dev/zero of=%s/more bs=1M count=200 status=none" % (place, place, place))
            used = self.box.usage(self.cid)[which]
            full = self.run("dd if=/dev/zero of=%s/x bs=1M count=200 2>&1 | grep -c 'No space'" % second)
            self.show(used["used_mb"] <= used["total_mb"] <= size and full == "1", "%s stop at %g GB" % (label, round(size / 1024, 1)), used)
            self.run("rm -f %s/big %s/more %s/x" % (place, place, second))

    def browser(self):
        print("Browser")
        if self.box.images.there("browser") is None:
            return self.show(None, "not downloaded yet. That happens when a chat first uses it")
        browsers, never = Browsers(self.box), threading.Event()
        self.run("mkdir -p /tmp/web && cd /tmp/web && echo '<title>It works</title><p>Hello from the container</p>' > index.html && (python3 -m http.server 8765 >/dev/null 2>&1 &) ; sleep 1")
        page = browsers.act(self.cid, self.cid, {"action": "open", "url": "http://localhost:8765/"}, never)[0]
        self.show("Hello from the container" in page, "it opens a web app that runs in the chat's container", page)
        name = self.box.container(self.cid) + "-browser"
        mounts = self.box._docker("inspect", "-f", "{{len .Mounts}} {{.HostConfig.ReadonlyRootfs}} {{.HostConfig.NetworkMode}}", name).stdout.decode().split()
        same = self.box._docker("inspect", "-f", "container:{{.Id}}", self.box.container(self.cid)).stdout.decode().strip()
        self.show(mounts == ["0", "true", same], "it has none of your folders, and the chat's network with its block", mounts)
        b = browsers.get(self.cid)
        b.fit((1500, 900))
        wide = browsers.act(self.cid, self.cid, {"action": "script", "text": "innerWidth"}, never)[0]
        self.show(wide == "1500", "it takes the size of the panel you watch it in", wide)
        b.take()
        try:
            b.post("Page.reload", {}, b.active, agent=True)
            through = True
        except Taken:
            through = False
        self.show(not through, "nothing from Claude gets through while you have control")
        browsers.close(self.cid)
        self.show(not self.box._docker("ps", "-aq", "--filter", "name=" + name).stdout.strip(), "it's gone when it's closed")

    def everything(self):
        try:
            for step in (self.container, self.network, self.folders, self.disk, self.browser):
                try:
                    step()
                except (SandboxError, OSError) as e:
                    self.show(False, "stopped early", e)
        finally:
            self.box._docker("rm", "-f", self.neighbour, check=False)
            for cid in (self.cid, self.second):
                try:
                    self.box.delete(cid, keep_archive=False)
                except SandboxError as e:
                    self.show(False, "cleaning up", e)
        print("\nResult: %(PASS)d passed, %(FAIL)d failed, %(SKIP)d skipped" % self.counts)
        return 1 if self.counts["FAIL"] else 0


def check(box):
    return Check(box).everything()


def accept_all(listener):
    while True:
        try:
            listener.accept()[0].close()
        except OSError:
            return
