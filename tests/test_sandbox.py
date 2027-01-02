"""The sandbox on a real Docker, for working on Qubane itself. Needs Qubane to be installed, Docker access and sudo
without a password. Only touches chats it made, but briefly removes the network block, so don't use it while real
chats are running. Run from the source folder: QUBANE_TESTS=1 python3 -m unittest discover tests"""

import base64
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import unittest.mock
from unittest import mock

from qubane import check
from qubane.review import Reviews
from qubane.sandbox import NeedsConfirmation, Sandbox, SandboxError
from qubane.settings import Settings
from qubane.tools import Tools
from tests.test_chat import Beside

INSTALLED = os.environ.get("QUBANE_TESTS") == "1" and os.path.exists("/etc/qubane.json")


def docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True).stdout.strip()


class OneChat(unittest.TestCase):
    def setUp(self):
        with open("/etc/qubane.json") as f:
            data = json.load(f)["data"]
        self.box = Sandbox(Settings(data, workspace_mb=64, temp_mb=48, archive_mb=32, changes_mb=48, min_free_gb=1, command_timeout=20, max_output_chars=2000))
        self.cid = self.box.create("Test: a/b")
        self.live = os.path.realpath(tempfile.mkdtemp(dir=os.path.expanduser("~")))
        with open(self.live + "/file.txt", "w") as f:
            f.write("original")

    def tearDown(self):
        if self.box.store.chat(self.cid):
            kept = self.box.delete(self.cid)
            if kept:
                shutil.rmtree(kept)
        with open("/proc/self/mountinfo") as f:
            self.assertNotIn(self.cid, f.read())  # nothing left mounted
        self.assertTrue(os.path.getsize(self.live + "/file.txt"))  # cleaning up never empties a live folder
        shutil.rmtree(self.live)

    def out(self, command, **kw):
        return self.box.run(self.cid, command, **kw)["output"].strip()


NETWORK = ["nsenter", "--net=/run/netns/qubane"] if os.path.exists("/run/netns/qubane") else []  # in its own distro, Docker has one of its own


def quiet(run):
    """Wait until nothing happens any more, also not in the moment between a subagent's end and its result coming in."""
    calm = 0
    while calm < 20:
        calm = 0 if run.state != "idle" or run.team.active() or run.pending() else calm + 1
        time.sleep(0.05)


@unittest.skipUnless(INSTALLED, "set QUBANE_TESTS=1 to run these")
class Real(OneChat):
    # -- what the page shows of the container

    def test_listing_files(self):
        self.assertEqual(self.box.list_files(self.cid), {"entries": [], "more": 0})
        self.assertIsNone(self.box._status(self.cid))  # looking starts nothing
        self.out("mkdir -p src/deep; echo hello > b.txt; echo x > src/a; touch 'A \u00e9'; ln -s / out; ln -s src in; echo kept > /archive/k; mkfifo p; mkdir closed; chmod 0 closed")
        got = self.box.list_files(self.cid)
        self.assertEqual([(n, k) for n, k, _ in got["entries"]], [("closed", "folder"), ("src", "folder"), ("A \u00e9", "file"), ("b.txt", "file"), ("in", "other"), ("out", "other"), ("p", "other")])
        self.assertEqual([e for e in got["entries"] if e[0] == "b.txt"][0][2], 6)
        self.assertEqual([e[0] for e in self.box.list_files(self.cid, path="src")["entries"]], ["deep", "a"])
        self.assertEqual([e[0] for e in self.box.list_files(self.cid, archive=True)["entries"]], ["k"])
        for path in ("out", "out/etc", "in", "b.txt", "closed", "../..", "src/../..", "nothing"):
            with self.assertRaises(SandboxError, msg=path):
                self.box.list_files(self.cid, path=path)
        self.box.stop(self.cid)
        self.assertEqual(len(self.box.list_files(self.cid)["entries"]), 7)
        self.assertNotEqual(self.box._status(self.cid), "running")
        self.out("chmod 700 closed; for i in $(seq 700); do : > src/$i; done")
        got = self.box.list_files(self.cid, path="src")
        self.assertEqual((len(got["entries"]), got["more"]), (500, 202))

    def test_a_terminal(self):
        from qubane.terminal import Terminals
        terminals = Terminals(self.box)
        self.addCleanup(terminals.close_all)
        with self.assertRaises(SandboxError):
            terminals.get(self.cid)
        t = terminals.get(self.cid, start=True, size=(91, 33))
        self.assertIs(terminals.get(self.cid, start=True), t)
        seen, over = [], threading.Event()

        def watch():
            for m in t.watch():
                seen.append(base64.b64decode(m.get("output", "")))
                if m.get("over"):
                    over.set()
        threading.Thread(target=watch, daemon=True).start()

        def until(text, seconds=15):
            end = time.time() + seconds
            while text not in b"".join(seen):
                self.assertLess(time.time(), end, b"".join(seen)[-500:])
                time.sleep(0.05)
        t.write(b"stty size; id -u; pwd\n")
        until(b"33 91\r\n%d\r\n/workspace" % os.getuid())
        t.resize(120, 40)
        time.sleep(0.5)
        t.write(b"stty size\n")
        until(b"40 120")
        t.write(b"sleep 1000\n")
        time.sleep(0.5)
        t.write(b"\x03echo still $((40+2))\n")
        until(b"still 42")
        t.write(b"yes | head -c 5000000; sleep 777 & echo flooded $((1+1))\n")
        until(b"flooded 2", 60)
        self.assertLessEqual(len(t.kept), 200000)
        self.assertEqual(self.box.stop_idle(now=time.time() + 1e6, only=self.cid), [])  # in use
        self.assertEqual(self.out("pgrep -c -f '^sleep 777'"), "1")
        t.write(b"exit\n")
        self.assertTrue(over.wait(20))
        self.assertEqual(self.out("pgrep -c -f '^sleep 777'"), "0")
        with self.assertRaises(SandboxError):
            t.write(b"x")
        again = terminals.get(self.cid, start=True)
        self.assertIsNot(again, t)
        self.box.stop(self.cid)  # the container goes: the terminal as well
        self.assertTrue(again.over.wait(20))

    # -- disks and folders that change

    def test_temporary_files_have_their_own_disk(self):
        self.assertIn("No space", self.out("dd if=/dev/zero of=/tmp/x bs=1M count=100 2>&1"))
        self.assertEqual(self.out("echo a > /workspace/a; cat /workspace/a; ls /var/tmp"), "a\nx")
        u = self.box.usage(self.cid)
        self.assertTrue(u["temp"]["used_mb"] > 30 and u["temp"]["total_mb"] < 49 and u["workspace"]["used_mb"] < 5, u)

    def test_raising_the_size(self):
        self.out("echo keep > /workspace/a; echo keep > /tmp/a")
        self.box.settings.workspace_mb, self.box.settings.temp_mb = 200, 20
        self.assertLess(self.box.usage(self.cid)["workspace"]["total_mb"], 65)  # not while it's in use
        self.box.stop(self.cid)
        self.assertEqual(self.out("cat /workspace/a /tmp/a"), "keep\nkeep")
        u = self.box.usage(self.cid)
        self.assertTrue(u["workspace"]["total_mb"] > 150 and 30 < u["temp"]["total_mb"] < 49, u)  # never smaller
        self.assertEqual(self.out("dd if=/dev/zero of=/workspace/x bs=1M count=120 2>&1 | grep -c 'No space'"), "0")
        self.box.stop(self.cid)
        with open(self.box._dir(self.cid, "workspace", "files", "a")):  # open somewhere: used as it is
            self.box.settings.workspace_mb = 300
            self.assertEqual(self.out("cat /workspace/a"), "keep")
        self.assertLess(self.box.usage(self.cid)["workspace"]["total_mb"], 201)

    def gone(self, given, real):
        name = self.box.add_folder(self.cid, given, "write")["name"]
        self.assertEqual(self.out("cat /shared/%s/file.txt" % name), "original")
        os.rename(real, real + "2")
        self.assertEqual(list(self.box.missing_folders(self.cid)), [name])
        r = self.box.start(self.cid)
        self.assertIn("deleted, moved or renamed", r["not_shared"][name])
        self.out("echo lost > /shared/%s/lost" % name)
        self.assertEqual((self.out("ls /shared"), os.listdir(real + "2")), ("", ["file.txt"]))
        second = self.box.add_folder(self.cid, given + "2", "read")["name"]  # under its new name it's a folder of its own
        self.assertEqual(self.out("ls /shared"), second)
        self.box.remove_folder(self.cid, second)
        os.mkdir(real)  # another folder with the old name: the chat gets that one, as the list says
        self.assertEqual(self.out("ls -A /shared/%s" % name), "")
        os.rmdir(real)
        os.rename(real + "2", real)
        self.assertEqual(self.out("cat /shared/%s/file.txt" % name), "original")
        self.assertEqual((self.box.start(self.cid)["problems"], self.box.missing_folders(self.cid)), ([], {}))
        os.rename(real, real + "2")  # swapped at once, without a moment in which it's gone
        os.mkdir(real)
        self.assertEqual(self.out("ls -A /shared/%s" % name), "")
        os.rmdir(real)
        os.rename(real + "2", real)
        self.assertIsNone(self.box.start(self.cid)["problems"] or None)

    def test_folder_that_is_renamed(self):
        self.gone(self.live, self.live)

    @unittest.skipUnless(os.path.isdir("/srv/c") and not os.path.isdir("/mnt/c"), "needs the stand-in for a Windows drive")
    def test_windows_folder_that_is_renamed(self):
        real = tempfile.mkdtemp(prefix="gone", dir="/srv/c")
        with open(real + "/file.txt", "w") as f:
            f.write("original")
        with unittest.mock.patch("qubane.paths.drive_mounts", return_value={"/srv/c": "C"}):
            self.gone("C:\\" + os.path.basename(real), real)
        shutil.rmtree(real)

    def test_delete_a_chat_whose_folder_is_gone(self):
        other = tempfile.mkdtemp(dir=os.path.expanduser("~"))
        self.box.add_folder(self.cid, other, "write")
        self.box.start(self.cid)
        os.rmdir(other)
        self.box.delete(self.cid)
        self.assertIsNone(self.box.store.chat(self.cid))

    # -- subagents

    def test_subagents_and_their_containers(self):
        from qubane.engine import Engine
        from qubane.links import Links
        from tests.fake_claude import FakeClaude
        claude = FakeClaude()
        self.addCleanup(claude.close)
        engine = Engine(self.box, Links(self.box.settings, claude=Beside(self.box.settings, claude.url)))
        self.out("echo parent > /workspace/a; mkdir d; echo old > d/b; echo t > /tmp/secret")
        name = self.box.add_folder(self.cid, self.live, "write")["name"]

        def agent(access, command, starts=True, **more):
            claude.others["Do it"], claude.theirs = [[("tool", "shell", {"command": command})], [("text", "Result.")]], []
            claude.script[:] = [[("tool", "spawn_agent", {"task": "Do it", "title": "My part!", "access": access, **more})], [("text", "Started.")], [("text", "Thanks.")]]
            run = engine.run(self.cid)
            run.send("Go")
            quiet(run)
            if not starts:
                return claude.last()
            return json.dumps(claude.theirs[1]["body"]["messages"][-1]), claude.last()
        out, result = agent("read", "cat a /shared/%s/file.txt; echo x > a; echo x > /shared/%s/new; ls /tmp; echo mine > /tmp/m && cat /tmp/m; nproc; cat /sys/fs/cgroup/memory.max" % (name, name))
        self.assertTrue("parent" in out and "original" in out and out.count("Read-only file system") == 2 and "mine" in out and "secret" not in out, out)
        self.assertIn("Its last message:]\\n\\nResult.\\n", result)
        self.assertFalse(os.path.exists(self.live + "/new"))
        out, result = agent("own", "echo changed > d/b; rm a; echo n > new.txt; ln -s /etc/passwd l; ls")
        self.assertIn("/workspace/agents/My-part", result)
        self.assertEqual(self.out("cat /workspace/a /workspace/d/b; cd /workspace/agents/My-part*; find . ! -type d | sort; cat d/b new.txt"), "parent\nold\n./d/b\n./l\n./new.txt\nchanged\nn")
        out, result = agent("own", "true")
        self.assertIn("didn't make or change any files", result)
        children = self.box.store.children(self.cid)
        self.assertEqual(len(children), 3)
        self.assertEqual([c for c in children if os.path.exists(self.box._dir(c)) or self.box._status(c)], [])  # nothing left of them but their messages
        # Only what was picked, and nothing else of the chat
        self.out("echo secret > /archive/s; mkdir -p ~/.local; echo secret > ~/.local/s; mkdir -p d/.git; echo g > d/.git/g; ln -s /workspace/a d/away; ln -s d/b link; echo locked > d/no; chmod 0 d/no")
        out, result = agent("picked", "find /workspace ! -type d | sort; cat d/b link; ls -A /archive /skills /shared /home/parent ~ 2>&1; env | grep -c parent; echo changed > d/b; echo n > new",
                            files=["d", "link", "/shared/%s/file.txt" % name])
        for there in ("/workspace/d/.git/g", "/workspace/d/away", "/workspace/d/b", "/workspace/shared/%s/file.txt" % name):
            self.assertIn(there + "\\n", out)
        self.assertEqual([w for w in ("secret", "/workspace/a\\n", "parent\\n") if w in out.replace("/home/parent", "")], [], out)
        self.assertIn("You have copies of: /workspace/d, /workspace/shared/%s/file.txt]" % name, json.dumps(claude.theirs[0]["body"]["messages"][0]))
        self.assertIn("/workspace/agents/My-part", result)
        self.assertEqual(self.out("cd $(ls -td /workspace/agents/My-part* | head -1); find . ! -type d | sort; cat d/b; cat /workspace/d/b"), "./d/b\n./new\nchanged\nold")
        self.out("chmod 600 d/no")
        for files, why in ((["nothing"], "There is no nothing."), (["/etc/passwd"], "isn't one of your files")):
            self.assertIn(why, agent("picked", "true", files=files, starts=False))
        agent("shared", "echo s > /workspace/s")
        self.assertEqual(self.out("cat /workspace/s"), "s")
        for c in self.box.store.children(self.cid):
            engine.delete(c, keep_archive=False)

    def test_a_message_brings_a_subagent_back(self):
        from qubane.engine import Engine
        from qubane.links import Links
        from tests.fake_claude import FakeClaude
        claude = FakeClaude()
        self.addCleanup(claude.close)
        engine = Engine(self.box, Links(self.box.settings, claude=Beside(self.box.settings, claude.url)))
        self.out("echo one > a")
        sh = lambda command: [("tool", "shell", {"command": command})]
        claude.others["Do it"] = [sh("echo two > a; echo x > /tmp/x"), [("text", "First.")], sh("cat a; ls /tmp/x"), [("text", "Second.")]]
        run = engine.run(self.cid)

        def say(*script):
            claude.script[:] = script
            run.send("Go")
            quiet(run)
        say([("tool", "spawn_agent", {"task": "Do it", "title": "Part", "access": "own"})])
        child = self.box.store.children(self.cid)[0]
        self.assertIsNone(self.box._status(child))
        say([("tool", "background", {"action": "message", "id": child, "text": "Look again"})])
        said = json.dumps(claude.theirs[-1]["body"]["messages"])
        self.assertTrue("made again" in said and "Look again" in said and "one\\nls: cannot access" in said and "wasn't used" not in said, said)
        self.assertIn("Second.", claude.last())
        self.assertEqual((self.out("cat a agents/Part*/a"), self.box._status(child)), ("one\ntwo", None))
        self.box.settings.idle_stop_minutes = 60
        self.box.store.update(self.cid, used=1)
        self.box.store.update(child, working=1)
        self.assertEqual(self.box.stop_idle(only=self.cid), [])  # a subagent works in it
        self.box.store.update(child, working=0)
        self.assertEqual(self.box.stop_idle(only=self.cid), [self.cid])
        engine.delete(child, keep_archive=False)

    def test_background_commands_in_a_container(self):
        from qubane.engine import Engine
        from qubane.links import Links
        from tests.fake_claude import FakeClaude
        claude = FakeClaude()
        self.addCleanup(claude.close)
        engine = Engine(self.box, Links(self.box.settings, claude=Beside(self.box.settings, claude.url)))
        run = engine.run(self.cid)

        def wait(what, seconds=40):
            end = time.time() + seconds
            while not what():
                self.assertLess(time.time(), end, ([i["data"] for i in self.box.store.items(self.cid)], len(claude.requests), run.state, run.pending()))
                time.sleep(0.05)
        back = lambda command: ("tool", "shell", {"command": command, "background": True})
        claude.script[:] = [[back("for i in 1 2 3; do echo step $i; sleep 3; done; exit 4"), back("cd /tmp; exec python3 -m http.server 8111"), back("nosuchthing")],
                            [("tool", "shell", {"command": "sleep 1; curl -s localhost:8111 | head -c 9"}), ("tool", "background", {"action": "output", "id": "cmd1"})], [("text", "Two run.")], [("text", "Heard it.")]]
        run.send("go")
        wait(lambda: len(claude.requests) == 4 and run.state == "idle")
        first = [b["content"] for b in claude.requests[1]["body"]["messages"][-1]["content"]]
        self.assertTrue("as cmd1" in first[0] and "as cmd2" in first[1] and "exit code 127" in first[2] and "nosuchthing: command not found" in first[2], first)
        second = [b["content"] for b in claude.requests[2]["body"]["messages"][-1]["content"]]
        self.assertTrue(second[0].startswith("<!DOCTYPE") and "step 1" in second[1], second)
        self.assertRegex(claude.last(), r"ended with exit code 4 after (9|10|11)s(.|\n)*step 1\\nstep 2\\nstep 3")
        self.assertNotIn(self.cid, self.box.stop_idle(now=time.time() + 7200, only=self.cid))  # one still runs
        claude.script[:] = [[("tool", "background", {"action": "stop", "id": "cmd2"})], [("tool", "shell", {"command": "curl -s localhost:8111 || echo gone"})], [("text", "ok")]]
        run.send("stop it")
        wait(lambda: len(claude.requests) == 7 and run.state == "idle")
        self.assertIn("gone", claude.last())
        claude.script[:] = [[back("sleep 100")], [("text", "ok")]]
        run.send("one more")
        wait(lambda: len(claude.requests) == 9 and run.state == "idle")
        self.box.stop(self.cid)
        wait(lambda: not run.team.jobs.active())
        time.sleep(0.5)
        self.assertEqual((len(claude.requests), "because the container was stopped" in json.dumps(run.pending())), (9, True))

    def test_skills_and_tasks_with_a_container(self):
        self.box.skills.save("tidy-up", "Tidies up", "Run /skills/tidy-up/run.sh")
        self.box.skills.add({"tidy-up/SKILL.md": (b"---\nname: tidy-up\ndescription: Tidies up\n---\nRun it", False), "tidy-up/run.sh": (b"#!/bin/sh\necho tidy", True)}, True)
        self.box.skills.lend(self.cid)
        self.assertEqual(self.out("/skills/tidy-up/run.sh; touch /skills/tidy-up/x 2>&1; ls -d /skills/tidy-up"), "tidy\ntouch: cannot touch '/skills/tidy-up/x': Read-only file system\n/skills/tidy-up")
        for mode in ("read", "own"):
            child = self.box.store.new_chat("Sub", parent=self.cid, mode=mode)
            self.assertIn("tidy\n", self.box.run(child, "/skills/tidy-up/run.sh; rm -r /skills/tidy-up 2>&1; ls /skills")["output"])
        self.assertIn("tidy-up", self.out("ls /skills"))
        self.box.skills.delete("tidy-up")
        self.box.skills.lend(self.cid)
        self.assertNotIn("tidy-up", self.out("ls /skills"))
        files = self.box.read_folder(self.cid, "/workspace")
        self.assertEqual(files, {})
        self.out("mkdir -p s/sub; echo hi > s/SKILL.md; echo '#!/bin/sh' > s/sub/go; chmod +x s/sub/go; ln -s /etc/passwd s/l")
        self.assertEqual({k: v[1] for k, v in self.box.read_folder(self.cid, "s").items()}, {"SKILL.md": False, "sub/go": True})

    def install(self, name, size=2):
        """What install_packages leaves behind, without needing the internet."""
        self.box.start(self.cid)
        self.box._exec(self.cid, "/bin/sh", "-c", 'printf "#!/bin/sh\necho $1 works\n" > /usr/bin/$1; chmod 755 /usr/bin/$1; head -c %dM /dev/urandom > /usr/lib/$1.data' % size, "sh", name, root=True)
        have = json.loads(self.box.chat(self.cid)["packages"])
        self.box.store.update(self.cid, system="changed", packages=json.dumps(have + [name]))

    def test_packages_stay(self):
        image = "qubane-chat:" + self.cid
        self.install("one")
        with mock.patch("qubane.sandbox.SETUP", "another"):  # a newer Qubane makes the container again
            r = self.box.start(self.cid)
            self.assertEqual((r["new_container"], r["packages_lost"], self.out("one")), (True, [], "one works"))
        docker("rmi", "-f", image)  # docker image prune -a, while the container still has them
        with mock.patch("qubane.sandbox.SETUP", "a third"):
            self.assertEqual((self.box.start(self.cid)["packages_lost"], self.out("one")), ([], "one works"))
        self.install("two")
        self.box._keep_packages(self.cid)
        self.assertTrue(4 <= self.box.usage(self.cid)["system_packages_mb"] < 5, self.box.usage(self.cid))
        docker("rm", "-f", self.box.container(self.cid))  # docker container prune
        r = self.box.start(self.cid)
        self.assertEqual((r["packages_lost"], self.out("one; two")), ([], "one works\ntwo works"))
        self.assertTrue(4 <= self.box.usage(self.cid)["system_packages_mb"] < 5, self.box.usage(self.cid))
        docker("rm", "-f", self.box.container(self.cid))
        docker("rmi", "-f", image)
        r = self.box.start(self.cid)
        self.assertEqual((r["packages_lost"], self.box.start(self.cid)["packages_lost"]), (["one", "two"], ["one", "two"]))
        self.box.told_packages_lost(self.cid)
        self.assertEqual(self.box.start(self.cid)["packages_lost"], [])
        self.install("three")
        self.box._keep_packages(self.cid)
        self.assertTrue(docker("images", "-q", image))
        self.box.delete(self.cid)
        self.assertFalse(docker("images", "-q", image))

    def test_the_graphics_card(self):
        self.install("one")
        there = tempfile.mkdtemp(dir=self.live)
        os.mkdir(there + "/lib")
        with open(there + "/lib/nvidia-smi", "w") as f:
            f.write("#!/bin/sh\necho a card\n")
        os.chmod(there + "/lib/nvidia-smi", 0o755)
        os.chmod(there, 0o755)
        look = "echo hi > keep; ls /dev/fuse; nvidia-smi; echo $LD_LIBRARY_PATH; one; touch %s/x" % there
        with mock.patch("qubane.sandbox.GPU", "/dev/fuse"), mock.patch("qubane.sandbox.GPU_FILES", there):
            self.assertIn("cannot access '/dev/fuse'", self.out(look + " 2>&1"))
            self.box.set_gpu(self.cid, True)
            out = self.out(look + " 2>&1")
            self.assertTrue(out.startswith("/dev/fuse\na card\n%s/lib\none works\n" % there) and "Read-only" in out, out)
            self.box.set_gpu(self.cid, False)
            out = self.out(look + " 2>&1")
            self.assertTrue("cannot access" in out and "not found" in out and "one works" in out and there + "/lib\n" not in out, out)
            self.box.set_gpu(self.cid, True)
        self.assertEqual(self.out("cat keep; one; ls /dev/fuse 2>&1 | grep -c cannot"), "hi\none works\n1")  # the card is gone from the PC

    def test_subagents_see_what_the_chat_sees(self):
        name = self.reviewed()
        self.out("cd /shared/%s; echo two > edit.txt; rm gone.txt; echo n > new; echo kept > /archive/k; mkdir -p ~/.local/bin; printf '#!/bin/sh\necho tool\n' > ~/.local/bin/tool; chmod 755 ~/.local/bin/tool; "
                 "d=$(python3 -m site --user-site); mkdir -p $d; echo 'x = 5' > $d/ofchat.py" % name)
        self.install("one")
        look = "cd /shared/%s && cat edit.txt; ls gone.txt; cat new /archive/k; tool; one; python3 -c 'import ofchat; print(ofchat.x)'; touch new2 /archive/x" % name
        children = {}
        for mode in ("read", "own"):
            child = children[mode] = self.box.store.new_chat("Sub", parent=self.cid, mode=mode)
            self.box.store.add_folder(child, name, "chat", "%s/%s" % (self.cid, name), "read")
            self.addCleanup(lambda child=child: self.box.store.chat(child) and self.box.delete(child, keep_archive=False))
            out = self.box.run(child, "{ " + look + "; } 2>&1")["output"]
            self.assertTrue(out.startswith("two\nls: ") and "\nn\nkept\ntool\none works\n5\n" in out and out.count("Read-only") == 2, out)
        child = children["read"]
        ask = lambda command: self.box.run(child, command)["output"].strip()
        self.assertEqual(self.box.missing_folders(child), {})
        self.assertEqual(self.box.real_path(self.box.store.folders(child)[0]), self.live)
        self.out("echo three > /shared/%s/edit.txt" % name)
        self.assertEqual(ask("cat /shared/%s/edit.txt" % name), "three")  # at once
        r, _ = self.changes(name)
        self.box.review_finish(self.cid, name, r["token"], [c["id"] for c in r["changes"]], True)  # the layer is taken apart for a moment
        self.assertEqual(open(self.live + "/edit.txt").read(), "three\n")
        self.out("echo four > /shared/%s/edit.txt" % name)
        self.assertEqual(ask("cat /shared/%s/edit.txt" % name), "four")
        self.assertEqual(open(self.live + "/edit.txt").read(), "three\n")
        self.assertFalse(os.path.exists(self.box._dir(self.cid, "changes", name, "base")))  # it's still a layer, not a copy
        stop = threading.Event()  # the subagent is in the folder while the user takes everything back
        t = threading.Thread(target=self.box.run, args=(child, "cd /shared/%s; sleep 30" % name), kwargs={"cancel": stop})
        t.start()
        time.sleep(1)
        r, _ = self.changes(name)
        self.box.review_finish(self.cid, name, r["token"], [c["id"] for c in r["changes"]], False)
        self.assertEqual(self.out("cat /shared/%s/edit.txt" % name), "four")  # waits until nobody is in it, as with the chat's own programs
        stop.set()
        t.join()
        self.assertEqual((self.out("cat /shared/%s/edit.txt" % name), ask("cat /shared/%s/edit.txt" % name)), ("three", "three"))
        self.assertEqual(self.box.stop_idle(now=self.box.chat(child)["used"] + 3599, only=self.cid), [])  # its subagent was busy a moment ago
        self.box.stop(self.cid)
        self.assertNotEqual(self.box._status(child), "running")
        self.assertEqual(ask("cat /shared/%s/edit.txt" % name), "three")  # starts both
        self.box.set_level(self.cid, name, "write")
        self.out("echo five > /shared/%s/edit.txt" % name)
        self.assertEqual(ask("cat /shared/%s/edit.txt" % name), "five")
        self.box.remove_folder(self.cid, name)
        self.assertEqual(ask("ls /shared"), "")  # taken from the chat, taken from its subagents

    # -- review changes

    def tree(self, root):
        out = {}
        for folder, dirs, files in os.walk(root):
            for n in dirs + files:
                p = os.path.join(folder, n)
                out[os.path.relpath(p, root)] = "-> " + os.readlink(p) if os.path.islink(p) else "/" if os.path.isdir(p) else open(p, errors="replace").read()
        return out

    def reviewed(self):
        for path, text in (("keep.txt", "keep"), ("edit.txt", "one\ntwo\nthree\n"), ("gone.txt", "bye"), ("sub/deep/a.py", "a = 1\n"), ("old/x", "x"), ("old/y", "y"), ("again/m", "m"), ("again/n", "n"), (".git/config", "[core]\n")):
            os.makedirs(os.path.dirname(os.path.join(self.live, path)), exist_ok=True)
            with open(os.path.join(self.live, path), "w") as f:
                f.write(text)
        return self.box.add_folder(self.cid, self.live, "review")["name"]

    def changes(self, name):
        r = self.box.review(self.cid, name)
        return r, {c["path"]: c for c in r["changes"]}

    def test_review(self):
        name = self.reviewed()
        before = self.tree(self.live)
        self.assertEqual(self.box.note_changes(self.cid), {name: 0})
        out = self.out("""cd /shared/%s && cat edit.txt >/dev/null && sed -i s/two/TWO/ edit.txt && echo new > sub/new.txt && rm gone.txt && rm -r old && rm -r again && mkdir again && echo m2 > again/m
            echo b > sub/deep/b.py; mkdir empty; echo x >> .git/config; echo keep > /tmp/k; printf keep > keep.txt; chmod +x sub/new.txt; ln -s keep.txt link; ln -s /etc/passwd out; ls""" % name)
        self.assertEqual(out.split(), ["again", "edit.txt", "empty", "file.txt", "keep.txt", "link", "out", "sub"])
        self.assertEqual(self.tree(self.live), before)  # nothing happened in the real folder
        self.assertGreater(self.box.note_changes(self.cid)[name], 5)
        r, c = self.changes(name)
        self.assertEqual({p: x["what"] for p, x in c.items()}, {"edit.txt": "changed", "sub/new.txt": "new", "gone.txt": "deleted", "old": "deleted", "again/m": "changed", "again/n": "deleted",
                                                                 "sub/deep/b.py": "new", "empty": "new folder", "link": "link", "out": "link"})  # keep.txt is the same as before
        self.assertEqual((r["git"], c["old"]["files"], bool(c["out"]["problem"]), any(x["conflict"] for x in c.values())), (1, 2, True, False))
        diff = self.box.review_difference(self.cid, name, r["token"], c["edit.txt"]["id"])["diff"]
        self.assertIn("-two\n+TWO\n", diff)
        self.out("echo CHANGED AFTER > /shared/%s/edit.txt" % name)  # what is applied is what was shown
        picked = [c[p]["id"] for p in ("edit.txt", "sub/new.txt", "old", "again/m", "again/n", "link", "out", "empty")]
        results = self.box.review_finish(self.cid, name, r["token"], picked, True)
        self.assertEqual([p for p, x in c.items() if results.get(x["id"])], ["out"])
        now = self.tree(self.live)
        self.assertEqual((now["edit.txt"], now["sub/new.txt"], now["again/m"], now["link"], now["gone.txt"], now["empty"]), ("one\nTWO\nthree\n", "new\n", "m2\n", "-> keep.txt", "bye", "/"))
        self.assertTrue("old" not in now and "again/n" not in now and "sub/deep/b.py" not in now and "out" not in now)
        self.assertEqual(now[".git/config"], "[core]\n")
        self.assertTrue(os.stat(self.live + "/sub/new.txt").st_mode & 0o100)
        # The rest is still waiting, and what was applied is the real file again for the model.
        self.assertEqual({p for p in self.changes(name)[1]}, {"gone.txt", "sub/deep/b.py", "out", "edit.txt"})  # edit.txt: with what came after
        with open(self.live + "/sub/new.txt", "w") as f:
            f.write("yours")
        self.assertIn("yours", self.out("cat /shared/%s/sub/new.txt" % name))
        r, c = self.changes(name)
        self.box.review_finish(self.cid, name, r["token"], [x["id"] for x in c.values()], False)
        self.assertEqual(self.changes(name)[1], {})
        self.assertEqual(self.out("cat /shared/%s/gone.txt; ls /shared/%s/sub/deep" % (name, name)), "byea.py")

    def test_review_joins_what_was_only_renamed(self):
        name = self.reviewed()
        def put(path, data):
            os.makedirs(os.path.dirname(os.path.join(self.live, path)), exist_ok=True)
            with open(os.path.join(self.live, path), "wb") as f:
                f.write(data)
        for n in range(3):
            put("IMG_%d.jpg" % n, b"\xff\xd8\0" + b"%d" % n * 5000)
        for p in ("a.txt", "in/b.txt", "in/c.txt"):
            put("Old box/" + p, p.encode() * 10)
        os.makedirs(self.live + "/Old box/nothing")
        put("Mixed/one.txt", b"one one")
        put("Mixed/two.txt", b"two two")
        date = os.stat(self.live + "/IMG_0.jpg").st_mtime_ns
        self.out("""cd /shared/%s; mv IMG_0.jpg Beach.jpg; mkdir 2026; mv IMG_1.jpg 2026/; mv IMG_2.jpg Hill.jpg; echo more >> Hill.jpg
            mv "Old box" "New box"; echo extra > "New box/extra.txt"; mkdir Else; mv Mixed/one.txt Else/; rm -r Mixed""" % name)
        r, c = self.changes(name)
        shown = {x["path"]: x["what"] for x in r["changes"] if "part" not in x}
        self.assertEqual(shown, {"Beach.jpg": "renamed", "2026/IMG_1.jpg": "renamed", "Hill.jpg": "new", "IMG_2.jpg": "deleted", "New box": "renamed", "New box/extra.txt": "new", "Else/one.txt": "new", "Mixed": "deleted"})
        by = {x["path"]: x for x in r["changes"] if "part" not in x}
        self.assertEqual((by["Beach.jpg"]["from"], by["New box"]["from"], by["New box"]["files"], by["Mixed"]["moved"]), ("IMG_0.jpg", "Old box", 3, 1))
        self.assertEqual(self.box.note_changes(self.cid), {name: len(shown)})  # the chat says the same number
        self.assertEqual(self.box.review_difference(self.cid, name, r["token"], by["Beach.jpg"]["id"])["pictures"], ["new"])
        self.assertEqual(self.box.review_picture(self.cid, name, r["token"], by["Beach.jpg"]["id"], "new")[:4], b"\xff\xd8\x000")
        self.assertEqual(self.box.review_picture(self.cid, name, r["token"], by["IMG_2.jpg"]["id"], "old")[:4], b"\xff\xd8\x002")
        with self.assertRaisesRegex(SandboxError, "renamed"):  # not one without the other
            self.box.review_finish(self.cid, name, r["token"], [next(x["id"] for x in r["changes"] if x["path"] == "IMG_0.jpg")], True)
        results = self.box.review_finish(self.cid, name, r["token"], [by[p]["id"] for p in ("Beach.jpg", "New box", "New box/extra.txt")], True)
        self.assertEqual(results, {by[p]["id"]: None for p in ("Beach.jpg", "New box", "New box/extra.txt")})
        now = self.tree(self.live)
        self.assertEqual((now["New box/in/c.txt"], now["New box/nothing"], now["New box/extra.txt"], "Old box" in now, "IMG_0.jpg" in now), ("in/c.txt" * 10, "/", "extra\n", False, False))
        self.assertEqual(os.stat(self.live + "/Beach.jpg").st_mtime_ns, date)  # the real file moved, and wasn't written again
        r, c = self.changes(name)
        by = {x["path"]: x for x in r["changes"] if "part" not in x}
        self.assertEqual(sorted(by), ["2026/IMG_1.jpg", "Else/one.txt", "Hill.jpg", "IMG_2.jpg", "Mixed"])
        self.assertIn("extra", self.out("cd /shared/%s; cat 'New box/extra.txt'; ls" % name))
        self.box.review_finish(self.cid, name, r["token"], [by["2026/IMG_1.jpg"]["id"]], False)  # taken back as a whole
        self.assertEqual(self.out("cd /shared/%s; ls IMG_1.jpg; ls 2026 2>&1" % name).split()[0], "IMG_1.jpg")
        self.assertNotIn("2026/IMG_1.jpg", {x["path"] for x in self.changes(name)[0]["changes"]})
        put("Beach.jpg", b"yours")
        self.out("cd /shared/%s; mv Beach.jpg Sea.jpg" % name)
        r, c = self.changes(name)
        n = next(x["id"] for x in r["changes"] if x["what"] == "renamed")
        put("Beach.jpg", b"yours, and changed since")
        self.assertIn("changed after", self.box.review_finish(self.cid, name, r["token"], [n], True)[n])
        self.assertTrue(os.path.exists(self.live + "/Beach.jpg") and not os.path.exists(self.live + "/Sea.jpg"))

    def test_review_never_loses_what_is_too_large(self):
        name = self.reviewed()
        def put(path, data):
            os.makedirs(os.path.dirname(os.path.join(self.live, path)), exist_ok=True)
            with open(os.path.join(self.live, path), "wb") as f:
                f.write(data)
        for n in range(3):
            put("film%d.mp4" % n, bytes([n + 1]) * ((1 << 20) + 1))
        put("Films/a.mp4", b"a" * (1 << 20) + b"1")
        with unittest.mock.patch("qubane.review.MOST_MB", 1):  # as if they were hundreds of MB
            self.out("cd /shared/%s; mv film0.mp4 one.mp4; mv film1.mp4 two.mp4; mv film2.mp4 three.mp4; echo x >> three.mp4; mv Films Movies" % name)
            r, c = self.changes(name)
            by = {x["path"]: x for x in r["changes"] if "part" not in x}
            self.assertEqual({p: x["what"] for p, x in by.items()}, {"one.mp4": "renamed", "two.mp4": "renamed", "Movies": "renamed", "three.mp4": "new", "film2.mp4": "deleted"})
            self.assertEqual(set(self.box.review_finish(self.cid, name, r["token"], [by[p]["id"] for p in ("one.mp4", "two.mp4", "Movies")], True).values()), {None})
            self.assertEqual((os.path.getsize(self.live + "/two.mp4"), os.path.exists(self.live + "/film1.mp4"), os.path.exists(self.live + "/Movies/a.mp4")), ((1 << 20) + 1, False, True))
        self.out("cd /shared/%s; rm three.mp4; mv film2.mp4 five.mp4 2>/dev/null; rm -f five.mp4; mkdir Kept; cp one.mp4 Kept/one.mp4; rm one.mp4; printf z | dd of=Kept/one.mp4 conv=notrunc 2>/dev/null" % name)
        with unittest.mock.patch("qubane.review.MOST_MB", 1):
            r, c = self.changes(name)
        self.assertTrue(c["Kept/one.mp4"]["problem"] and "isn't deleted" in c["one.mp4"]["problem"], c)

    def test_review_deletes_last(self):
        name = self.reviewed()
        self.out("cd /shared/%s; rm gone.txt; echo n > fresh.txt; echo more >> edit.txt" % name)
        r, c = self.changes(name)
        real = Reviews._write

        def write(fd, change, place):
            if change["path"] == "fresh.txt":
                raise OSError(28, "No space left on device")
            return real(fd, change, place)
        with unittest.mock.patch.object(Reviews, "_write", staticmethod(write)):
            results = self.box.review_finish(self.cid, name, r["token"], [x["id"] for x in c.values()], True)
        self.assertIn("Not deleted", results[c["gone.txt"]["id"]])
        self.assertTrue(os.path.exists(self.live + "/gone.txt") and results[c["edit.txt"]["id"]] is None)
        r, c = self.changes(name)
        self.assertEqual(sorted(c), ["fresh.txt", "gone.txt"])

    def test_review_shows_pictures(self):
        name = self.reviewed()
        with open(self.live + "/p.png", "wb") as f:
            f.write(b"\x89PNG\0old")
        self.out("cd /shared/%s; printf '\\211PNG\\0new!' > p.png; cp p.png q.png" % name)
        r, c = self.changes(name)
        for path, pictures in (("p.png", ["old", "new"]), ("q.png", ["new"])):
            self.assertEqual(self.box.review_difference(self.cid, name, r["token"], c[path]["id"])["pictures"], pictures)
        self.assertEqual([self.box.review_picture(self.cid, name, r["token"], c["p.png"]["id"], w) for w in ("old", "new")], [b"\x89PNG\0old", b"\x89PNG\0new!"])
        self.out("echo text >> /shared/%s/edit.txt" % name)
        r, c = self.changes(name)
        with self.assertRaises(SandboxError):
            self.box.review_picture(self.cid, name, r["token"], c["edit.txt"]["id"], "new")

    def test_review_of_a_folder_made_again(self):
        name = self.reviewed()
        make = "cd /shared/%s; rm -r again; mkdir again; echo m2 > again/m; echo p > again/p" % name
        self.out(make)
        r, c = self.changes(name)
        self.assertEqual({p: x["what"] for p, x in c.items()}, {"again/m": "changed", "again/n": "deleted", "again/p": "new"})
        self.box.review_finish(self.cid, name, r["token"], [c["again/m"]["id"]], True)
        r, c = self.changes(name)
        self.assertEqual(sorted(c), ["again/n", "again/p"])
        self.box.review_finish(self.cid, name, r["token"], [c["again/n"]["id"]], False)
        r, c = self.changes(name)
        self.assertEqual((sorted(c), self.out("cat /shared/%s/again/n" % name)), (["again/p"], "n"))
        self.assertEqual(self.box.note_changes(self.cid), {name: 1})
        self.box.review_finish(self.cid, name, r["token"], [c["again/p"]["id"]], True)
        self.assertEqual((self.changes(name)[1], self.box.note_changes(self.cid)), ({}, {name: 0}))
        self.assertEqual({p: t for p, t in self.tree(self.live).items() if p.startswith("again/")}, {"again/m": "m2\n", "again/n": "n", "again/p": "p\n"})
        self.out(make)
        r, c = self.changes(name)
        self.box.review_finish(self.cid, name, r["token"], [x["id"] for x in c.values()], False)
        self.assertEqual(self.out("cat /shared/%s/again/m; ls /shared/%s/again" % (name, name)).split(), ["m2", "m", "n", "p"])

    def test_what_comes_after_the_review_was_opened_stays(self):
        name = self.reviewed()
        self.out("cd /shared/%s; echo seen > edit.txt; mkdir box; echo 1 > box/a" % name)
        r, c = self.changes(name)
        self.out("cd /shared/%s; echo more >> edit.txt; echo later > later.txt; echo 2 > box/b" % name)
        self.assertEqual(set(self.box.review_finish(self.cid, name, r["token"], [x["id"] for x in c.values()], True).values()), {None})
        self.assertEqual(self.out("cd /shared/%s; cat edit.txt later.txt box/a box/b" % name), "seen\nmore\nlater\n1\n2")
        with open(self.live + "/edit.txt") as f:
            self.assertEqual(f.read(), "seen\n")
        self.assertEqual(set(self.changes(name)[1]), {"edit.txt", "later.txt", "box/b"})
        r, c = self.changes(name)
        self.out("echo again > /shared/%s/later.txt" % name)
        self.box.review_finish(self.cid, name, r["token"], [x["id"] for x in c.values()], False)
        self.assertEqual(self.out("cd /shared/%s; cat edit.txt later.txt; ls box" % name), "seen\nagain\na")

    def test_review_counts_what_can_be_reviewed(self):
        name = self.reviewed()
        with open(self.live + "/large", "wb") as f:
            f.write(b"q" * (5 << 20))
        self.out("cd /shared/%s; rm edit.txt; touch large" % name)
        os.unlink(self.live + "/edit.txt")
        self.assertEqual((self.box.note_changes(self.cid), self.changes(name)[1]), ({name: 0}, {}))
        self.box.run(self.cid, "(sleep 1; mkdir -p /shared/%s/new/sub) >/dev/null 2>&1 &" % name)
        self.box.note_changes(self.cid)
        time.sleep(2)
        with self.assertRaises(NeedsConfirmation):  # nobody has counted it yet
            self.box.remove_folder(self.cid, name)
        self.assertEqual(set(self.changes(name)[1]), {"new/sub"})

    def test_folders_of_another_chat(self):
        other = self.box.create("The other one")
        self.addCleanup(lambda: self.box.store.chat(other) and self.box.delete(other, False))
        self.box.run(other, "mkdir -p src; echo theirs > src/a; echo kept > /archive/k; ln -s /etc src/away")
        at = self.box._dir(other)
        for path in (self.box.settings.data, self.box.settings.data + "/skills", at + "/temp", at + "/workspace.img", self.box.settings.data + "/chats", at + "/workspace/home", at + "/workspace/files/src/away"):
            with self.assertRaises((SandboxError, NeedsConfirmation), msg=path):
                self.box.add_folder(self.cid, path)
        with self.assertRaisesRegex(SandboxError, "own workspace"):
            self.box.start(self.cid)
            self.box.add_folder(self.cid, self.box._dir(self.cid))
        for path, name, inside_ in ((at, "The-other-one-workspace", "src"), ("\\\\wsl.localhost\\Ubuntu" + (at + "/archive").replace("/", "\\"), "The-other-one-archive", "k"), (at + "/workspace/files/src", "src", "a\naway")):
            f = self.box.add_folder(self.cid, path, "write" if name == "src" else "read")
            self.assertEqual((f["name"], self.out("ls /shared/%s" % f["name"])), (name, inside_))
        self.out("echo mine > /shared/src/b; echo no > /shared/The-other-one-workspace/x 2>/dev/null || true")
        self.assertEqual(self.box.run(other, "cat src/a src/b; ls")["output"], "theirs\nmine\nsrc\n")
        # Its container and its disk don't have to be in use.
        self.box.stop(self.cid)
        self.box.stop(other)
        for which in ("workspace", "archive"):
            self.box._root("disk-down", other, which)
        self.assertEqual(self.box.missing_folders(self.cid), {})
        self.assertEqual(self.out("cat /shared/src/b /shared/The-other-one-archive/k"), "mine\nkept")
        self.assertEqual(self.box.run(other, "echo again >> src/b; cat src/b")["output"], "mine\nagain\n")
        self.assertEqual(self.out("cat /shared/src/b"), "mine\nagain")
        self.box.delete(other, False)
        self.assertEqual(set(self.box.missing_folders(self.cid)), {"src", "The-other-one-workspace", "The-other-one-archive"})
        self.assertEqual(self.out("ls /shared"), "")

    def test_a_disk_in_use_elsewhere_is_left_alone(self):
        self.out("head -c 3000000 /dev/urandom > f; md5sum f > sum")
        image, before = self.box._dir(self.cid, "workspace.img"), self.box.settings.workspace_mb
        hold = subprocess.Popen(["sudo", "-n", "unshare", "-m", "sleep", "60"], stderr=subprocess.DEVNULL)
        time.sleep(1)
        if hold.poll() is not None:
            self.skipTest("only root can keep a disk in use")
        try:
            size = os.path.getsize(image)
            self.box.settings.workspace_mb = before + 1024
            self.box.stop(self.cid)
            self.assertFalse(self.box.usage(self.cid)["temp"]["grows"])
            with self.assertLogs("qubane", "WARNING") as said:
                self.assertEqual(self.out("md5sum -c sum"), "f: OK")
            self.assertIn("workspace.img was not enlarged: another program still uses it", said.output[0])
            self.assertEqual(os.path.getsize(image), size)
            self.assertTrue(self.box.usage(self.cid)["workspace"]["grows"])
        finally:
            subprocess.run(["sudo", "-n", "pkill", "-P", str(hold.pid)], check=False)
            hold.kill()
            self.box.settings.workspace_mb = before

    def test_files_with_the_same_name_and_large_ones(self):
        self.assertEqual([self.box.write_new(self.cid, "/workspace/uploads", n, b"x") for n in ("data.csv", "data.csv", "data.csv", "文件", "文件")],
                         ["/workspace/uploads/" + n for n in ("data.csv", "data (2).csv", "data (3).csv", "文件", "文件 (2)")])
        self.out("yes 'a line' | head -c 15000000 > big.log; echo end >> big.log")
        tools = Tools(self.box)
        said = tools.run(self.cid, "read", {"path": "big.log", "first_line": 2000000, "lines": 2}, None, None)[0]
        self.assertTrue(said.startswith("2000000  a line\n2000001  a line\n[More lines follow. Go on with first_line 2000002.]"), said)
        self.assertIn("end", tools.run(self.cid, "read", {"path": "big.log", "first_line": 2142858}, None, None)[0])

    def test_deleting_a_chat_deletes_its_subagents(self):
        self.box.start(self.cid)
        child = self.box.store.new_chat("kid", parent=self.cid, mode="own")
        self.box.start(child)
        self.box.run(child, "echo kept > a")
        with open(self.box.open_folder(self.cid) + "/open", "w"), self.assertRaisesRegex(SandboxError, "open in another program"):
            self.box.delete(self.cid, False)
        self.assertEqual((self.box.run(child, "cat a")["output"], self.out("ls")), ("kept\n", "open"))  # nothing is gone yet
        self.box.delete(self.cid, False)
        self.assertEqual((self.box.store.chat(child), os.path.exists(self.box._dir(child)), docker("ps", "-aq", "--filter", "name=" + self.box.container(child))), (None, False, ""))
        self.cid = self.box.create("again")

    def test_review_conflicts(self):
        name = self.reviewed()
        self.out("cd /shared/%s; echo claude > edit.txt; echo claude > fresh.txt; rm gone.txt" % name)
        self.box.note_changes(self.cid)
        time.sleep(0.02)
        for p in ("edit.txt", "fresh.txt", "gone.txt"):
            with open(os.path.join(self.live, p), "w") as f:
                f.write("yours " + p)
        self.out("echo claude again >> /shared/%s/edit.txt" % name)
        r, c = self.changes(name)
        self.assertEqual({p: x["conflict"] for p, x in c.items()}, {"edit.txt": True, "fresh.txt": True, "gone.txt": True})
        with open(os.path.join(self.live, "edit.txt"), "w") as f:
            f.write("and once more")
        results = self.box.review_finish(self.cid, name, r["token"], [x["id"] for x in c.values()], True)
        self.assertIn("after you opened", results[c["edit.txt"]["id"]])
        self.assertEqual((self.tree(self.live)["edit.txt"], self.tree(self.live)["fresh.txt"]), ("and once more", "claude\n"))
        with self.assertRaises(SandboxError):
            self.box.review_finish(self.cid, name, "0" * 16, [0], True)

    def test_review_is_careful(self):
        """Everything in the layer is the model's: links and swapped folders must not lead anywhere."""
        outside = tempfile.mkdtemp(dir=os.path.expanduser("~"))
        with open(outside + "/victim", "w") as f:
            f.write("safe")
        name = self.reviewed()
        self.out("cd /shared/%s; mkdir -p dir/x; echo evil > dir/victim; echo evil > dir/x/y; mkfifo pipe; rm -r sub; ln -s %s sub; echo k > sub2" % (name, outside))
        r, c = self.changes(name)
        self.assertTrue(c["pipe"]["problem"] and c["sub"]["problem"])
        os.symlink(outside, self.live + "/dir")  # and the real folder may have a link in the way too
        results = self.box.review_finish(self.cid, name, r["token"], [c["dir/victim"]["id"], c["dir/x/y"]["id"], c["sub2"]["id"]], True)
        self.assertTrue(results[c["dir/victim"]["id"]] and results[c["dir/x/y"]["id"]] and not results[c["sub2"]["id"]])
        self.assertEqual(self.tree(outside), {"victim": "safe"})
        for bad in ("../../etc/passwd", "/etc/passwd", "a/../b", ".."):
            with self.assertRaises(SandboxError):
                self.box._ask_root("review-drop", self.cid, name, stdin=json.dumps([{"path": bad, "seen": {}}]).encode())
        shutil.rmtree(outside)

    def test_review_shows_what_matters(self):
        name = self.reviewed()
        self.out("""cd /shared/%s; mkdir repo && git -C repo init -q && echo code > repo/a.py""" % name)
        shutil.copytree(self.live + "/sub", self.live + "/proj")
        subprocess.run(["git", "-C", self.live + "/proj", "init", "-q"], check=True)
        self.out(r"""cd /shared/%s; mv proj moved; chmod +x edit.txt; mkdir -p d/e; ln -s ../.. d/e/up; ln -s d/e/up/../../secret odd; ln -s d/e/up fine; printf 'a = 1 # note\rimport os\n\xe2\x80\xaeevil\n' > tricky.py; ln -sf edit.txt keep.txt; rm -r old""" % name)
        self.box.note_changes(self.cid)
        with open(self.live + "/old/later", "w") as f:
            f.write("mine")
        r, c = self.changes(name)
        self.assertTrue(c["proj"]["history"] and c["edit.txt"]["runs"] and c["old"]["conflict"])
        self.assertTrue(c["odd"]["problem"] and not c["d/e/up"]["problem"] and not c["fine"]["problem"], c)
        diff = self.box.review_difference(self.cid, name, r["token"], c["tricky.py"]["id"])["diff"]
        self.assertIn("note\u27e8U+000D\u27e9import os", diff)
        self.assertIn("\u27e8U+202E\u27e9evil", diff)
        with open(self.live + "/old/later2", "w") as f:
            f.write("mine")
        wrong = self.box.review_finish(self.cid, name, r["token"], [x["id"] for x in c.values() if not x["problem"]], True)
        self.assertIn("after you opened", wrong[c["old"]["id"]])
        r, c = self.changes(name)
        self.box.review_finish(self.cid, name, r["token"], [x["id"] for x in c.values() if not x["problem"]], True)
        self.assertIn("ref", self.out("cat /shared/%s/moved/.git/HEAD" % name))  # The model's copy of the history is still there
        self.assertEqual(os.stat(self.live + "/edit.txt").st_mode & 0o111, 0o111)

    def test_review_never_goes_through_a_link_above(self):
        os.makedirs(self.live + "/site/bin")
        os.makedirs(self.live + "/other/bin")
        name = self.box.add_folder(self.cid, self.live + "/site/bin", "review")["name"]
        self.out("echo evil > /shared/%s/tool" % name)
        r, c = self.changes(name)
        os.rename(self.live + "/site", self.live + "/site2")
        os.symlink("other", self.live + "/site")
        with self.assertRaises(SandboxError):
            self.box.review_finish(self.cid, name, r["token"], [0], True)
        self.assertEqual(os.listdir(self.live + "/other/bin"), [])

    def test_the_folder_that_was_shown_is_shared(self):
        os.makedirs(self.live + "/assets")
        os.makedirs(self.live + "/diary")
        shown = self.box.look_at_folder(self.live + "/assets")["path"]
        os.rmdir(self.live + "/assets")
        os.symlink("diary", self.live + "/assets")
        with self.assertRaisesRegex(SandboxError, "another folder now"):
            self.box.add_folder(self.cid, shown, confirmed=True, seen=shown)
        with self.assertRaises(NeedsConfirmation) as e:
            self.box.add_folder(self.cid, self.live + "/assets")
        self.assertEqual(self.box.add_folder(self.cid, e.exception.path, seen=e.exception.path, confirmed=True)["path"], self.live + "/diary")

    def test_output_that_somebody_else_fills(self):
        self.box.write_file(self.cid, "/workspace/a", b"small")
        self.out("""cat > /tmp/flood.py <<'X'
import glob, os
while True:
    for p in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            if b"st_size" in open(p, "rb").read() and int(p.split("/")[2]) != os.getpid():
                with open(p.replace("cmdline", "fd/1"), "wb") as f:
                    for _ in range(400): f.write(b"x" * (1 << 20))
        except OSError: pass
X
        nohup python3 /tmp/flood.py >/dev/null 2>&1 &""")
        used = 0
        for _ in range(12):
            try:
                self.box.read_file(self.cid, "/workspace/a")
            except (SandboxError, ValueError) as e:
                used += "far more output" in str(e)
        self.out("pkill -f flood.py")
        with open("/proc/self/status") as f:
            peak = int(next(line for line in f if line.startswith("VmHWM")).split()[1]) // 1024
        self.assertLess(peak, 400)
        print("\n    flooded %d of 12 reads, most memory %d MB" % (used, peak))

    def test_review_levels_and_restarts(self):
        name = self.reviewed()
        self.out("echo claude > /shared/%s/edit.txt" % name)
        self.box.note_changes(self.cid)
        for call in (lambda **k: self.box.set_level(self.cid, name, "write", **k), lambda **k: self.box.remove_folder(self.cid, name, **k)):
            with self.assertRaisesRegex(NeedsConfirmation, "1 file there"):
                call()
        self.assertEqual(self.box.expire(time.time() + 99 * 86400, only=self.cid), [])
        self.box.stop(self.cid)
        self.assertEqual([p for p in self.changes(name)[1]], ["edit.txt"])  # also while it's stopped
        self.assertEqual(self.out("cat /shared/%s/edit.txt" % name), "claude")
        self.box.stop(self.cid)
        r, c = self.changes(name)
        self.assertEqual(self.box.review_finish(self.cid, name, r["token"], [0], True), {0: None})
        self.assertEqual(self.tree(self.live)["edit.txt"], "claude\n")
        self.out("cd /shared/%s; echo two > edit.txt" % name)
        self.box.run(self.cid, "cd /shared/%s; sleep 300 >/dev/null 2>&1 &" % name)  # a program that uses the folder isn't stopped for this
        r, c = self.changes(name)
        self.box.review_finish(self.cid, name, r["token"], [0], False)
        self.assertEqual(self.out("pgrep -fc '^sleep 300'"), "1")
        self.out("pkill sleep; sleep 0.3")
        self.assertEqual(self.out("cat /shared/%s/edit.txt" % name), "claude")
        self.box.set_level(self.cid, name, "write", confirmed=True)
        self.out("echo direct > /shared/%s/edit.txt" % name)
        self.assertEqual(self.tree(self.live)["edit.txt"], "direct\n")
        self.box.set_level(self.cid, name, "review")
        self.assertEqual(self.changes(name)[1], {})

    # -- running things

    def test_run(self):
        r = self.box.run(self.cid, "echo out; echo err >&2; exit 3")
        self.assertEqual((r["exit_code"], sorted(r["output"].split())), (3, ["err", "out"]))
        r = self.box.run(self.cid, "seq 100000")
        self.assertTrue(r["output"].startswith("1\n2\n") and r["output"].endswith("100000\n") and r["omitted"] > 0 and len(r["output"]) < 2100)

    def test_timeout_stops_everything(self):
        start = time.time()
        r = self.box.run(self.cid, "(setsid sleep 777 &) ; sleep 778", timeout=1)
        self.assertTrue(r["timed_out"] and time.time() - start < 8)
        self.assertEqual(self.out("pgrep -c 'sleep' -a | tail -1; pgrep -f 'sleep 77[78]' | wc -l").split()[-1], "0")

    def test_cancel(self):
        stop = threading.Event()
        threading.Timer(1, stop.set).start()
        r = self.box.run(self.cid, "sleep 60", cancel=stop)
        self.assertTrue(r["cancelled"] and not r["timed_out"])

    def test_background_program_keeps_running(self):
        start = time.time()
        r = self.box.run(self.cid, "while true; do echo tick; sleep 0.1; done & echo started")
        self.assertIn("started", r["output"])
        self.assertLess(time.time() - start, 5)
        self.assertFalse(r["timed_out"])
        self.assertNotEqual(self.out("pgrep -c bash"), "0")

    def test_files(self):
        self.box.write_file(self.cid, "a b/-x.bin", b"\0\xff hi")
        self.assertEqual(self.box.read_file(self.cid, "a b/-x.bin"), b"\0\xff hi")
        with self.assertRaises(SandboxError):
            self.box.read_file(self.cid, "missing")
        self.out("ln -s %s/file.txt /workspace/link" % self.live)  # a link to a real file of yours
        with self.assertRaises(SandboxError):
            self.box.read_file(self.cid, "link")

    # -- folders

    def test_levels(self):
        f = self.box.add_folder(self.cid, self.live)  # before the container exists
        where = "/shared/%s/" % f["name"]
        self.assertEqual(self.out("cat %sfile.txt" % where), "original")
        self.assertIn("Read-only", self.out("echo x > %sfile.txt" % where))
        self.box.set_level(self.cid, f["name"], "write")
        self.out("echo x > %snew.txt" % where)
        self.assertEqual(os.stat(self.live + "/new.txt").st_uid, os.getuid())
        self.box.set_level(self.cid, f["name"], "read")
        self.assertIn("Read-only", self.out("rm %snew.txt" % where))
        self.assertTrue(os.path.exists(self.live + "/new.txt"))
        with self.assertRaisesRegex(SandboxError, "already shared"):
            self.box.add_folder(self.cid, self.live + "/.")

    def test_remove_while_in_use(self):
        f = self.box.add_folder(self.cid, self.live, "write")
        self.box.start(self.cid)
        docker("exec", "-d", self.box.container(self.cid), "sh", "-c", "exec 5>/shared/%s/log; trap '' TERM; while :; do sleep 1; done" % f["name"])
        time.sleep(0.5)
        r = self.box.remove_folder(self.cid, f["name"])
        self.assertTrue(r["stopped"])
        self.assertFalse(r["restarted"])
        self.assertEqual(self.out("ls /shared"), "")

    def test_link_out_of_a_shared_folder(self):
        os.symlink("/etc/passwd", self.live + "/link")
        f = self.box.add_folder(self.cid, self.live)
        self.assertNotIn(os.path.expanduser("~"), self.out("cat /shared/%s/link" % f["name"]))

    def test_broad_and_forbidden(self):
        home = os.path.expanduser("~")
        with self.assertRaises(NeedsConfirmation):
            self.box.add_folder(self.cid, home)
        for path in ("/run", self.box.settings.data):
            with self.assertRaisesRegex(SandboxError, "can't be shared"):
                self.box.add_folder(self.cid, path, confirmed=True)
        self.assertEqual(self.box.store.folders(self.cid), [])

    def test_missing_folder_does_not_block_the_chat(self):
        gone = tempfile.mkdtemp(dir=os.path.expanduser("~"))
        self.box.add_folder(self.cid, gone)
        ok = self.box.add_folder(self.cid, self.live)
        os.rmdir(gone)
        r = self.box.start(self.cid)
        self.assertEqual(len(r["problems"]), 1)
        self.assertEqual(self.out("cat /shared/%s/file.txt" % ok["name"]), "original")

    # -- stopping, crashing, expiring

    def test_stop_and_resume(self):
        f = self.box.add_folder(self.cid, self.live)
        self.out("echo keep > note")
        self.box.stop(self.cid)
        r = self.box.start(self.cid)
        self.assertEqual((r["new_container"], r["files_lost"], r["problems"]), (False, False, []))
        self.assertEqual(self.out("cat note /shared/%s/file.txt" % f["name"]), "keep\noriginal")

    def test_after_a_crash(self):
        f = self.box.add_folder(self.cid, self.live)
        self.out("echo keep > note")
        docker("kill", self.box.container(self.cid))  # ended without Qubane knowing
        self.assertEqual(self.out("cat note /shared/%s/file.txt" % f["name"]), "keep\noriginal")

    def test_after_wsl_shutdown(self):
        """Every mount and the network block are gone, but the files and the container are still there."""
        f = self.box.add_folder(self.cid, self.live)
        self.out("echo keep > note")
        docker("kill", self.box.container(self.cid))
        with open("/proc/self/mountinfo") as m:
            for where in reversed([line.split(" ")[4] for line in m if self.cid in line.split(" ")[4]]):
                subprocess.run(["sudo", "-n", "umount", where], check=True)
        subprocess.run(["sudo", "-n", "rm", "-rf", "--one-file-system", "/run/qubane/" + self.cid], check=True)  # /run is empty after a restart
        subprocess.run(["sudo", "-n", self.box.settings.helper, "network-down"], check=True)
        # Started behind Qubane's back, it must not run on an unlimited folder in place of its disk.
        self.assertEqual(docker("start", self.box.container(self.cid)), "")
        self.assertEqual(self.out("cat note /shared/%s/file.txt" % f["name"]), "keep\noriginal")
        self.assertLess(self.box.usage(self.cid)["workspace"]["total_mb"], 65)
        self.assertIn("table inet qubane", subprocess.run(["sudo", "-n", *NETWORK, "nft", "list", "ruleset"], capture_output=True, text=True).stdout)

    def test_limits(self):
        self.assertIn("No space", self.out("dd if=/dev/zero of=big bs=1M count=80"))
        self.assertIn("No space", self.out("dd if=/dev/zero of=/archive/big bs=1M count=80"))
        info = json.loads(docker("inspect", self.box.container(self.cid)))[0]["HostConfig"]
        total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        self.assertTrue(0 < info["Memory"] <= min(8 * 1024 ** 3, total * 0.76))
        self.assertFalse(info["Privileged"])

    def test_a_larger_workspace_at_once(self):
        """Also while a program has a file there open. Lowering it changes nothing."""
        size = lambda: self.box.usage(self.cid)["workspace"]["total_mb"]
        self.out("echo keep > note; (exec 5>>open; sleep 300; echo end >&5) > /dev/null 2>&1 &")
        self.assertLess(size(), 65)
        self.box.store.update(self.cid, workspace_gb=1)
        self.box.fit(self.cid)
        with open("/proc/self/status") as f:
            can = int(f.read().split("CapBnd:")[1].split()[0], 16) >> 24 & 1  # Linux wants this right for it, which root has in WSL, but not everywhere
        if not can:
            self.assertLess(size(), 65)
            self.assertTrue(self.box.usage(self.cid)["workspace"]["grows"])
            self.box.stop(self.cid)
            self.out("sleep 300 > /dev/null 2>&1 &")
        self.assertGreater(size(), 900)
        self.assertEqual(self.out("dd if=/dev/zero of=big bs=1M count=300 status=none && stat -c %s big; cat note; pgrep -c sleep"), "%d\nkeep\n2" % (300 << 20))  # with the one that keeps the container running
        self.box.store.update(self.cid, workspace_gb=0)
        self.box.fit(self.cid)
        self.box.stop(self.cid)
        self.assertEqual(self.out("stat -c %s big; cat note"), "%d\nkeep" % (300 << 20))
        self.assertGreater(size(), 900)
        self.box.stop(self.cid)
        self.assertEqual(subprocess.run(["sudo", "-n", "e2fsck", "-f", "-n", self.box._dir(self.cid, "workspace.img")], capture_output=True).returncode, 0)

    @unittest.skipUnless(os.uname().machine == "x86_64", "only there")
    def test_32_bit_programs(self):
        """A system call as they make it: blocked with a word on why, and working when the chat allows it. Everything else stays as it was."""
        call = "/usr/bin/python3 -c \"%s\"" % check.CALL_32BIT
        r = self.box.run(self.cid, call)
        self.assertIn("The user can allow them", r["blocked"])
        with self.assertRaisesRegex(SandboxError, "32-bit programs are blocked"):
            self.box.install_packages(self.cid, ["libc6:i386"])
        self.out("echo keep > ~/note")
        self.box.set_bits32(self.cid, True)
        r = self.box.run(self.cid, call)
        self.assertRegex(r["output"], r"^\d+\n$")
        self.assertEqual(r["blocked"], "")
        self.assertEqual(self.out("cat ~/note; grep -E '^(NoNewPrivs|Seccomp):' /proc/self/status; python3 -c 'import socket; socket.socket(40)' 2>&1 | tail -1"),
                         "keep\nNoNewPrivs:\t1\nSeccomp:\t2\nPermissionError: [Errno 1] Operation not permitted")
        self.assertEqual([n for n in os.listdir(self.box._dir(self.cid)) if n.startswith("seccomp")], [])
        self.box.set_bits32(self.cid, False)
        self.assertIn("blocked", self.box.run(self.cid, call)["blocked"])

    def test_memory_that_runs_out(self):
        """The command says so, and a higher limit works at once. A lower one waits until nothing runs."""
        self.box.settings.memory_gb = 0.5
        take = "python3 -c 'x = bytearray(900 << 20); print(len(x))'"
        r = self.box.run(self.cid, take + " | cat")
        self.assertRegex(r["out_of_memory"], "^The container reached its limit of 0.5 GB of memory")
        self.assertEqual(self.box.run(self.cid, "echo fine")["out_of_memory"], "")
        self.box.store.update(self.cid, memory_gb=1.5, cpus=0.5)
        self.box.fit(self.cid)
        limits = lambda: docker("inspect", "-f", "{{.HostConfig.Memory}} {{.HostConfig.NanoCpus}} {{.HostConfig.MemorySwap}}", self.box.container(self.cid)).split()
        self.assertEqual(limits(), [str(1536 << 20), "500000000", str(1536 << 20)])
        r = self.box.run(self.cid, take)
        self.assertEqual((r["output"], r["out_of_memory"]), ("943718400\n", ""))
        self.assertLess(self.box.in_use(self.cid), 300)
        self.box.store.update(self.cid, memory_gb=0, cpus=0)
        self.out("true")
        self.assertEqual(limits()[0], str(1536 << 20))
        self.box.stop(self.cid)
        self.out("true")
        self.assertEqual(limits()[0], str(512 << 20))

    def test_archive_survives_delete(self):
        self.out("mkdir /archive/sub; echo kept > /archive/sub/a; ln -s /etc/hostname /archive/link")
        kept = self.box.delete(self.cid)
        self.assertEqual(os.path.getsize(kept + "/sub/a"), 5)
        self.assertTrue(os.path.islink(kept + "/link"))
        self.assertFalse(os.path.exists(self.box._dir(self.cid)))
        self.assertEqual(docker("ps", "-aq", "--filter", "name=" + self.cid), "")
        shutil.rmtree(kept)

    def test_expire(self):
        self.out("echo gone > note; echo kept > /archive/a")
        later, mine = time.time() + 15 * 86400, {"only": self.cid}
        self.assertEqual(self.box.expire(later, **mine), [])  # running chats are left alone
        self.box.stop(self.cid)
        self.assertEqual(self.box.expire(**mine), [])
        self.box.settings.expire_days = 0
        self.assertEqual(self.box.expire(later, **mine), [])  # 0 means never
        self.box.settings.expire_days = 14
        self.box.store.update(self.cid, pinned=1)
        self.assertEqual(self.box.expire(later, **mine), [])
        self.box.store.update(self.cid, pinned=0)
        self.box.store.update(self.cid, used=time.time() - 15 * 86400)
        self.box.open_folder(self.cid)  # looking at the files counts as using the chat
        self.assertEqual(self.box.expire(**mine), [])
        with open(self.box._dir(self.cid, "workspace", "files", "note")):  # open in another program
            self.assertEqual(self.box.expire(later, **mine), [])
            self.assertEqual(self.box._status(self.cid), "stopped")  # still whole
        self.assertEqual(self.box.expire(later, **mine), [self.cid])
        with self.assertRaisesRegex(SandboxError, "archive is still there"):
            self.box.open_folder(self.cid)
        self.assertEqual(os.listdir(self.box.open_folder(self.cid, archive=True)), ["a"])
        with mock.patch.object(self.box, "_create_container", side_effect=SandboxError("no")), self.assertRaises(SandboxError):
            self.box.start(self.cid)
        r = self.box.start(self.cid)  # the notice survives a failed start, and stays until someone was told
        self.assertEqual((r["new_container"], r["files_lost"], self.box.start(self.cid)["files_lost"]), (True, True, True))
        self.box.told_files_lost(self.cid)
        self.assertFalse(self.box.start(self.cid)["files_lost"])
        self.assertEqual(self.out("ls; cat /archive/a"), "kept")

    def test_idle_stop(self):
        later, mine = time.time() + 7200, {"only": self.cid}
        self.box.start(self.cid)
        self.assertEqual(self.box.stop_idle(**mine), [])
        t = threading.Thread(target=self.box.run, args=(self.cid, "sleep 3"))
        t.start()
        time.sleep(1.5)
        self.assertEqual(self.box.stop_idle(later, **mine), [])  # a command is running
        t.join()
        self.assertEqual(self.box.stop_idle(later, **mine), [self.cid])
        self.assertEqual(self.box._status(self.cid), "stopped")

    def test_two_starts_at_once(self):
        results, errors = [], []

        def go():
            try:
                results.append(self.box.run(self.cid, "echo hi")["output"])
            except Exception as e:
                errors.append(e)
        threads = [threading.Thread(target=go) for _ in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual((results, errors), (["hi\n"] * 4, []))

    # -- permissions, names and programs that stay

    def test_planted_programs_never_run_as_root(self):
        f = self.box.add_folder(self.cid, self.live)
        self.box.start(self.cid)
        for name in ("sh", "bash", "python3", "head", "cat", "apt-get", "dpkg"):
            self.box.write_file(self.cid, "/home/agent/.local/bin/" + name, b"#!/bin/dash\nid -u >> /tmp/planted\nexit 0\n")
        self.out("/bin/chmod +x ~/.local/bin/*")
        docker("exec", "-d", "-w", "/shared/" + f["name"], self.box.container(self.cid), "/usr/bin/sleep", "999")
        time.sleep(0.3)
        self.assertEqual(self.box.remove_folder(self.cid, f["name"])["stopped"], ["sleep"])
        self.box.read_file(self.cid, "/etc/hostname")
        with self.assertRaises(SandboxError):  # there is no such package, and it must say so
            self.box.install_packages(self.cid, ["no-such-package-at-all"])
        self.assertNotIn("0", self.out("/usr/bin/cat /tmp/planted 2>/dev/null").split())

    def test_archive_never_writes_through_a_link(self):
        victim = self.live + "/file.txt"
        self.out("ln -s %s /archive/x" % victim)
        with open(self.box.open_folder(self.cid) + "/open", "w"), self.assertRaisesRegex(SandboxError, "open in another program"):
            self.box.delete(self.cid)
        self.assertEqual([n for n in os.listdir(os.path.join(self.box.settings.data, "archive")) if self.cid in n], [])
        self.out("rm /archive/x; echo EVIL > /archive/x")
        kept = self.box.delete(self.cid)
        with open(victim) as a, open(kept + "/x") as b:
            self.assertEqual((a.read(), b.read()), ("original", "EVIL\n"))
        shutil.rmtree(kept)

    def test_awkward_archive(self):
        self.out("mkdir /archive/d; echo a > /archive/d/f; chmod 000 /archive/d/f /archive/d /archive")
        docker("exec", "-u", "0", self.box.container(self.cid), "sh", "-c", "cp /bin/true /archive/root; chmod 4755 /archive/root")
        kept = self.box.delete(self.cid)
        with open(kept + "/d/f") as f:
            self.assertEqual(f.read(), "a\n")
        info = os.stat(kept + "/root")
        self.assertEqual((info.st_uid, info.st_mode & 0o7000), (os.getuid(), 0))  # not a root program on your side
        shutil.rmtree(kept)

    def test_delete_without_archive(self):
        self.out("echo a > /archive/f")
        self.assertIsNone(self.box.delete(self.cid, keep_archive=False))
        self.assertEqual([n for n in os.listdir(os.path.join(self.box.settings.data, "archive")) if self.cid in n], [])

    def test_strange_chat_ids(self):
        victim = self.live + "/file.txt"
        for cid in (victim, "../qubane.db", "", "network", None):
            for call in (self.box.start, self.box.stop, self.box.delete, lambda c: self.box.run(c, "ls"), lambda c: self.box.remove_folder(c, "x")):
                with self.assertRaises(SandboxError, msg=cid):
                    call(cid)
        self.assertEqual(os.path.getsize(victim), 8)
        self.assertTrue(self.box.store.chat(self.cid))

    def test_failed_write_keeps_the_old_file(self):
        self.box.write_file(self.cid, "keep.sh", b"old")
        self.out("chmod 755 keep.sh; ln -s keep.sh link")
        with self.assertRaisesRegex(SandboxError, "No space"):
            self.box.write_file(self.cid, "keep.sh", b"x" * 80 * 1048576)
        self.assertEqual(self.box.read_file(self.cid, "keep.sh"), b"old")
        self.box.write_file(self.cid, "link", b"new")
        self.assertEqual(self.out("cat keep.sh; stat -c %a keep.sh; ls -A"), "new755\nkeep.sh\nlink")
        self.out("mkfifo pipe")
        for call in (lambda: self.box.read_file(self.cid, "pipe"), lambda: self.box.write_file(self.cid, "pipe", b"x"), lambda: self.box.write_file(self.cid, "/etc/x", b"x")):
            with self.assertRaises(SandboxError):
                call()

    def test_large_files_are_never_cut_silently(self):
        self.out("head -c 11000000 /dev/zero > big")
        with self.assertRaisesRegex(SandboxError, "10.5 MB"):
            self.box.read_file(self.cid, "big")

    def test_docker_unreachable(self):
        f = self.box.add_folder(self.cid, self.live, "write")
        self.box.start(self.cid)
        with mock.patch.dict(os.environ, DOCKER_HOST="unix:///nowhere.sock"):
            for call in (lambda: self.box.remove_folder(self.cid, f["name"]), lambda: self.box.set_level(self.cid, f["name"], "read"), lambda: self.box.delete(self.cid)):
                with self.assertRaises(SandboxError):
                    call()
        self.assertEqual([x["level"] for x in self.box.store.folders(self.cid)], ["write"])  # nothing was claimed that didn't happen

    def test_what_is_shared_always_matches_the_list(self):
        f = self.box.add_folder(self.cid, self.live, "write")
        self.box.start(self.cid)
        where = "/shared/%s/" % f["name"]
        with mock.patch.object(self.box, "_sync", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.box.set_level(self.cid, f["name"], "read")
        self.assertIn("Read-only", self.out("echo x > %sfile.txt" % where))  # finished by the next command
        self.box.store.delete_folder(self.cid, f["name"])  # still mounted, but not on the list
        self.assertEqual(self.out("ls /shared"), "")
        with mock.patch.object(self.box, "_sync", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.box.add_folder(self.cid, self.live)
        self.assertEqual(self.out("cat %sfile.txt" % where), "original")

    def test_folder_that_is_away_for_a_while(self):
        f = self.box.add_folder(self.cid, self.live)
        self.box.start(self.cid)
        os.rename(self.live, self.live + "-away")
        try:
            with self.assertRaisesRegex(SandboxError, "isn't shared right now"):
                self.box.set_level(self.cid, f["name"], "write")
            self.assertEqual(len(self.box.run(self.cid, "true")["problems"]), 1)
        finally:
            os.rename(self.live + "-away", self.live)
        self.assertEqual(self.out("cat /shared/%s/file.txt" % f["name"]), "original")

    def test_failed_add_shares_nothing(self):
        self.box.start(self.cid)
        with mock.patch("qubane.sandbox.paths.resolve", return_value=mock.Mock(kind="linux", path="/srv/gone", base="gone")), self.assertRaises(SandboxError):
            self.box.add_folder(self.cid, "/srv/gone")
        self.assertEqual((self.box.store.folders(self.cid), self.out("ls /shared")), ([], ""))

    def test_busy_is_an_error(self):
        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=16, stderr=b"busy", stdout=b"")), self.assertRaises(SandboxError):
            self.box._root("network-up")

    def test_interrupting_stops_the_command(self):
        def boom(text):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.box.run(self.cid, "echo hi; sleep 4321", on_output=boom)
        self.assertEqual(self.out("pgrep -xf 'sleep 4321'; true"), "")

    def test_background_program_survives_a_command_that_just_made_it(self):
        r = self.box.run(self.cid, "sleep 555 & sleep 0.5", timeout=1.6)  # Docker itself waits 2 more seconds
        self.assertEqual((r["timed_out"], r["exit_code"]), (False, 0))
        self.assertNotEqual(self.out("pgrep -xf 'sleep 555'; true"), "")

    def test_slow_reader_gets_everything(self):
        seen = []
        self.box.run(self.cid, "seq 30000", on_output=lambda t: (seen.append(t), time.sleep(0.4)))
        self.assertTrue("".join(seen).endswith("30000\n") and len("".join(seen)) == len("".join("%d\n" % n for n in range(1, 30001))))

    def test_odd_commands(self):
        self.assertEqual(self.out("# " + "x" * 300000 + "\necho long; cat; exit 0"), "long")
        self.assertEqual(self.box.run(self.cid, "# " + "x" * 300000 + "\nexit 7")["exit_code"], 7)
        self.assertEqual(self.out("printf 'a\\xc3'"), "a\ufffd")
        with self.assertRaises(SandboxError):
            self.box.run(self.cid, "echo \0")

    def test_stopping_during_a_command(self):
        self.box.start(self.cid)
        threading.Timer(1, self.box.stop, [self.cid]).start()
        self.assertTrue(self.box.run(self.cid, "sleep 30")["container_stopped"])

    def test_open_before_first_use(self):
        where = self.box.open_folder(self.cid)
        with open(where + "/mine.txt", "w") as f:
            f.write("hello")
        self.assertEqual(self.out("cat mine.txt"), "hello")

    def test_broken_neighbour_does_not_stop_cleanup(self):
        self.box.start(self.cid)
        self.box.stop(self.cid)
        bad = self.box.create("broken")
        self.box.store.update(bad, state="ready", used=0)
        real = self.box._status
        with mock.patch.object(self.box, "_status", side_effect=lambda c: (_ for _ in ()).throw(SandboxError("x")) if c == bad else real(c)), \
                mock.patch.object(self.box.store, "chats", return_value=[c for c in self.box.store.chats() if c["id"] in (bad, self.cid)]):
            self.assertEqual(self.box.expire(time.time() + 15 * 86400), [self.cid])
        self.box.store.delete_chat(bad)

    def test_stopping_a_command_that_prints_fast(self):
        for options in ({"timeout": 2}, {"cancel": threading.Event()}):
            if "cancel" in options:
                threading.Timer(1.5, options["cancel"].set).start()
            start = time.time()
            r = self.box.run(self.cid, "yes", **options)
            self.assertLess(time.time() - start, 12)
            self.assertEqual((r["timed_out"], r["cancelled"]), ("timeout" in options, "cancel" in options))
            self.assertTrue(r["output"].startswith("y\ny\n"))
        self.assertEqual(self.out("pgrep -x yes; true"), "")

    def test_interrupting_a_command_that_prints_fast(self):
        def boom(text):
            raise KeyboardInterrupt
        start = time.time()
        with self.assertRaises(KeyboardInterrupt):
            self.box.run(self.cid, "yes", on_output=boom)
        self.assertLess(time.time() - start, 12)
        self.assertEqual(self.out("pgrep -x yes; true"), "")

    def test_stopping_a_command_that_hides(self):
        for command in ("env -i sleep 4001", "env -i sh -c 'sleep 4001 & sleep 4001'", "env -i setsid -w sleep 4001"):
            r = self.box.run(self.cid, command, timeout=1)
            self.assertTrue(r["timed_out"], command)
            self.assertEqual(self.out("pgrep -xf 'sleep 4001'; true"), "", command)

    def test_slow_reader_at_the_time_limit(self):
        seen = []
        r = self.box.run(self.cid, "seq 200000", timeout=1, on_output=lambda t: (seen.append(t), time.sleep(0.1)))
        self.assertEqual((r["timed_out"], r["exit_code"], "".join(seen).endswith("200000\n")), (False, 0, True))

    def test_folder_swapped_for_a_link(self):
        """One chat can change a folder, another only reads a folder inside it. The first must not be able to turn that
        into any other folder of yours."""
        inner, private = self.live + "/sub", self.live + "/private"
        os.mkdir(inner)
        os.mkdir(private)
        with open(private + "/secret", "w") as f:
            f.write("SECRET")
        f = self.box.add_folder(self.cid, inner)
        self.box.start(self.cid)
        self.box.stop(self.cid)
        os.rename(inner, inner + "-old")
        os.symlink(private, inner)
        self.assertEqual(len(self.box.start(self.cid)["problems"]), 1)
        self.assertNotIn("secret", self.out("ls -R /shared"))
        r = subprocess.run(["sudo", "-n", self.box.settings.helper, "attach", self.cid, "x", "ro", "linux", inner, "0"], capture_output=True, text=True)
        self.assertIn("not a folder, or it moved", r.stderr)
        os.unlink(inner)
        os.rename(inner + "-old", inner)
        self.assertEqual(self.box.start(self.cid)["problems"], [])
        self.assertIn(f["name"], self.out("ls /shared"))

    def test_folder_replaced_by_another(self):
        f = self.box.add_folder(self.cid, self.live, "write")
        self.box.start(self.cid)
        os.rename(self.live, self.live + "-kept")
        try:
            self.assertEqual(self.out("ls /shared"), "")  # not the renamed one
            os.mkdir(self.live)
            with open(self.live + "/file.txt", "w") as g:
                g.write("new")
            self.assertEqual(self.out("cat /shared/%s/file.txt" % f["name"]), "new")
        finally:
            shutil.rmtree(self.live + "-kept")

    def test_interrupted_archive_copy(self):
        self.out("echo a > /archive/a")
        partial = os.path.join(self.box.settings.data, "archive", ".%s.partial" % self.cid)
        subprocess.run(["sudo", "-n", "install", "-d", "-m", "700", partial + "/x"], check=True)
        self.assertIsNone(self.box.delete(self.cid, keep_archive=False))
        self.assertFalse(os.path.lexists(partial))

    def test_container_from_an_older_version_loses_its_folders(self):
        f = self.box.add_folder(self.cid, self.live, "write")
        self.box.start(self.cid)
        docker("rm", "-f", self.box.container(self.cid))
        docker("run", "-d", "--name", self.box.container(self.cid), "-v", self.live + ":/live", self.box.settings.image)
        self.box.remove_folder(self.cid, f["name"])
        self.assertIsNone(self.box._status(self.cid))

    def test_open_shell_counts_as_use(self):
        self.box.start(self.cid)
        with self.box.using(self.cid):
            self.assertEqual(self.box.stop_idle(time.time() + 7200, only=self.cid), [])
        self.assertEqual(self.box.stop_idle(time.time() + 7200, only=self.cid), [self.cid])

    def test_closing_the_terminal_stops_the_command(self):
        import signal
        for sig in (signal.SIGHUP, signal.SIGTERM):
            p = subprocess.Popen(["qubane", "run", self.cid, "sleep 7001"], stdout=subprocess.DEVNULL)
            time.sleep(2.5)
            p.send_signal(sig)
            p.wait(30)
            self.assertEqual(self.out("pgrep -xf 'sleep 7001'; true"), "")

    def test_opening_a_deleted_chat(self):
        cid = self.box.create("gone")
        real = self.box.chat
        calls = []

        def chat(c):
            calls.append(c)
            if len(calls) == 2:
                self.box.store.delete_chat(cid)
            return real(c)
        with mock.patch.object(self.box, "chat", side_effect=chat), self.assertRaises(SandboxError):
            self.box.open_folder(cid)
        self.assertFalse(os.path.exists(self.box._dir(cid)))

    # -- the network block

    def test_no_internet(self):
        nets = "ls /sys/class/net; tail -n +2 /proc/net/route | wc -l"
        self.out("sh -c 'while sleep 0.2; do date +%s%N > beat; done' >/dev/null 2>&1 & python3 -m http.server 8123 --bind 127.0.0.1 >/dev/null 2>&1 & echo ok")
        self.assertIn("eth", self.out(nets))
        child = self.box.store.new_chat("Helper", parent=self.cid, mode="own")
        self.assertIn("eth", self.box.run(child, nets)["output"])
        self.box.set_offline(self.cid, True)  # while they run
        for cid in (self.cid, child):
            self.assertEqual(self.box.run(cid, nets)["output"].split(), ["lo", "0"])
            self.assertIn("no names", self.box.run(cid, "timeout 5 getent hosts example.com || echo no names")["output"])
        beat = self.out("cat beat")
        time.sleep(0.6)
        self.assertNotEqual(self.out("cat beat"), beat)  # programs go on
        self.assertIn("200 OK", self.out("curl -sI http://localhost:8123/"))
        self.box.stop(self.cid)
        self.assertEqual(self.out(nets).split(), ["lo", "0"])  # also after a restart
        self.box._remove_container(self.cid)
        self.assertEqual(self.out(nets).split(), ["lo", "0"])  # and in a new container
        another = self.box.store.new_chat("Later", parent=self.cid, mode="own")
        self.assertEqual(self.box.run(another, nets)["output"].split(), ["lo", "0"])
        self.box.set_offline(self.cid, False)
        for cid in (self.cid, child, another):
            self.assertIn("eth", self.box.run(cid, nets)["output"])
        self.assertIn("127.0.0.11", self.out("grep ^nameserver /etc/resolv.conf"))
        for cid in (child, another):
            self.box.delete(cid)

    def test_other_network_is_refused(self):
        self.box.settings.network = "qubane-test-other"
        docker("network", "create", "qubane-test-other")
        try:
            with self.assertRaisesRegex(SandboxError, "Qubane didn't make"):
                self.box.start(self.cid)
            self.assertIsNone(self.box._status(self.cid))
        finally:
            docker("network", "rm", "qubane-test-other")
            self.box.settings.network = "qubane"

    def test_block_returns_to_a_running_container(self):
        self.box.start(self.cid)
        subprocess.run(["sudo", "-n", self.box.settings.helper, "network-down"], check=True)
        self.box.run(self.cid, "true")
        rules = subprocess.run(["sudo", "-n", *NETWORK, "nft", "list", "table", "inet", "qubane"], capture_output=True, text=True).stdout
        self.assertIn("direction reply", rules)

    def test_after_network_prune(self):
        self.box.start(self.cid)
        self.out("echo keep > note")
        self.box.stop(self.cid)
        if docker("ps", "-q", "--filter", "network=qubane"):
            self.skipTest("another chat is running")
        docker("network", "rm", "qubane")
        self.assertFalse(self.box.start(self.cid)["new_container"])
        self.assertEqual(self.out("cat note; ip route 2>/dev/null; grep -c eth /proc/net/route"), "keep\n2")

    def test_32_bit_programs_are_blocked(self):
        from qubane.check import CALL_32BIT
        self.assertIn("blocked", self.out("python3 -c \"%s\" || echo blocked" % CALL_32BIT))

    def test_container_from_an_older_version_is_replaced(self):
        self.out("echo keep > note")
        self.box.stop(self.cid)
        docker("rm", self.box.container(self.cid))
        docker("create", "--name", self.box.container(self.cid), "--privileged", self.box.settings.image)
        self.assertTrue(self.box.start(self.cid)["new_container"])
        self.assertEqual(self.out("cat note"), "keep")

    # -- the helper refuses anything unusual

    def test_helper_refuses(self):
        self.box.start(self.cid)
        for args in (["attach", self.cid, "../x", "ro", "linux", self.live, "0"], ["attach", "../../etc", "x", "ro", "linux", self.live, "0"],
                     ["attach", self.cid, "x", "rw,suid", "linux", self.live, "0"], ["attach", self.cid, "x", "ro", "windows", "C:\\a,suid", "0"],
                     ["attach", self.cid, "x", "ro", "linux", "/etc/passwd", "0"], ["disk-delete", self.cid, "../x"], ["purge"], ["sh"]):
            r = subprocess.run(["sudo", "-n", self.box.settings.helper, *args], capture_output=True, text=True)
            self.assertEqual(r.returncode, 1, args)
        self.assertEqual(self.out("ls /shared"), "")


@unittest.skipUnless(INSTALLED, "set QUBANE_TESTS=1 to run these")
class Afterwards(OneChat):
    """What is still right after deletions, a crash, or with very much in a folder."""

    def reviewed(self, setup=""):
        if setup:
            subprocess.run(setup, shell=True, cwd=self.live, check=True)
        self.box.add_folder(self.cid, self.live, "review", name="r")

    def changes(self):
        got = self.box.review(self.cid, "r")
        return got["token"], {c["path"]: (c["what"], c["id"]) for c in got["changes"]}

    def test_deletions_below_a_folder_made_again(self):
        self.reviewed("mkdir -p dist/assets; echo 1 > dist/index.html; echo 1 > dist/assets/old.js; echo 1 > dist/assets/keep.js")
        self.out("cd /shared/r && rm -rf dist && mkdir -p dist/assets && echo 2 > dist/index.html && echo 2 > dist/assets/new.js")
        self.assertEqual(self.box.note_changes(self.cid), {"r": 4})
        token, changes = self.changes()
        self.assertEqual({p: w for p, (w, _) in changes.items()}, {"dist/index.html": "changed", "dist/assets/new.js": "new", "dist/assets/old.js": "deleted", "dist/assets/keep.js": "deleted"})
        self.box.review_finish(self.cid, "r", token, [i for _, i in changes.values()], True)
        self.assertEqual(sorted(os.listdir(self.live + "/dist/assets")), ["new.js"])
        self.assertEqual(self.out("ls /shared/r/dist/assets"), "new.js")

    def test_what_a_subagent_cannot_read_does_not_hold_up_the_rest(self):
        child = self.box.store.new_chat("Helper", parent=self.cid, mode="own")
        self.out("echo 1 > a; echo 1 > gone; mkdir d; echo 1 > d/x")
        self.box.give_copy(self.cid, child)
        self.box.run(child, "echo 2 > a; rm gone; echo s > secret; chmod 000 secret; chmod 000 d; mkdir e; echo 3 > $'e/new\\nline'")
        where, gone, closed = self.box.take_back(child, self.cid, "Helper")
        self.assertEqual((where, gone, closed), ("/workspace/agents/Helper", ['"gone"'], ['"d/"', '"secret"']))
        self.assertEqual(self.out("cd agents/Helper; find . -type f -printf x | wc -c; cat a e/*"), "2\n2\n3")
        self.assertEqual(self.box.take_back(child, self.cid, "Helper"), (None, [], ['"d/"', '"secret"']))  # nothing comes or is told twice
        self.box.run(child, "chmod 700 d; chmod 600 secret; echo more > d/y; cat /dev/zero > /home/agent/fill")  # its own disk is full too
        where, gone, closed = self.box.take_back(child, self.cid, "Helper")
        self.assertEqual((where, gone, closed), ("/workspace/agents/Helper-2", [], []))
        self.assertEqual(self.out("cd agents/Helper-2; find . -type f | sort; cat secret"), "./d/x\n./d/y\n./secret\ns")
        self.box.run(child, "rm /home/agent/fill; head -c 5000000 /dev/urandom > big; echo small > small")
        self.out("cat /dev/zero > fill")  # until the workspace is full
        for full in ("rm -rf agents/Helper-2", "truncate -s -2M fill"):  # there is no room for its folder, or only for a part
            with self.assertRaisesRegex(SandboxError, "^There is no space left"):
                self.box.take_back(child, self.cid, "Helper")
            self.assertEqual(self.out("ls agents | wc -l"), "2" if full.startswith("rm") else "1")
            self.out(full)
        self.out("rm fill")
        self.box.take_back(child, self.cid, "Helper")
        self.assertEqual(self.out("cat agents/Helper-2/small; stat -c %s agents/Helper-2/big"), "small\n5000000")
        self.box.delete(child)

    def test_commands_that_a_crash_left_running(self):
        from qubane.engine import Engine
        from qubane.links import Links
        now = lambda: time.clock_gettime(time.CLOCK_BOOTTIME)
        self.reviewed()
        self.out("echo ready")
        tick = "while sleep 0.1; do date +%s%N > /workspace/{0}; done"
        for name, root in ("mine", ()), ("roots", ("-u", "0:0")):  # as root, such as an install
            subprocess.run(["docker", "exec", "-d", *root, "-e", "QUBANE_RUN=" + name.encode().hex().ljust(24, "0"), self.box.container(self.cid), "/bin/bash", "-c", tick.format(name) if not root else "sleep 1000"], check=True)
        self.out("echo changed > /shared/r/file.txt")
        time.sleep(0.5)
        began = now()
        later = threading.Thread(target=self.box.run, args=(self.cid, "sleep 3; echo > /workspace/later"))
        ps = lambda: self.out("ps -eo args | grep -c '[s]leep 1000'; a=$(cat mine); sleep 0.5; [ $a = $(cat mine) ] && echo still || echo goes on")
        self.assertEqual(ps(), "1\ngoes on")
        later.start()
        time.sleep(1)
        self.box.end_left(self.cid, began)
        self.assertEqual(ps(), "1\ngoes on")  # somebody uses the chat, so it may be theirs
        later.join()
        self.box.end_left(self.cid, 1)
        self.assertEqual(ps(), "1\ngoes on")  # they began after that
        engine = Engine(self.box, Links(self.box.settings))
        self.assertEqual(engine.run(self.cid).changes, {"r": 0})
        engine.go_on()
        self.assertEqual(ps(), "0\nstill")
        self.assertEqual(engine.run(self.cid).changes, {"r": 1})
        self.assertEqual(self.out("ls /workspace/later"), "/workspace/later")
        engine.close()

    def test_an_emptied_folder_counts(self):
        self.reviewed("mkdir dist; echo 1 > dist/a")
        self.out("cd /shared/r && rm -rf dist && mkdir dist")
        self.assertEqual(self.box.note_changes(self.cid), {"r": 1})
        with self.assertRaises(NeedsConfirmation):
            self.box.remove_folder(self.cid, "r")

    def test_a_folder_in_place_of_a_file(self):
        self.reviewed("echo 1 > x")
        self.out("cd /shared/r && rm x && mkdir x && echo 2 > x/a")
        self.assertIn("in the way", self.box.review(self.cid, "r")["changes"][0]["problem"])
        os.remove(self.live + "/x")
        token, changes = self.changes()
        self.box.review_finish(self.cid, "r", token, [changes["x/a"][1]], True)
        self.assertEqual(self.out("cat /shared/r/x/a"), "2")
        self.assertEqual(self.changes()[1], {})

    def test_an_old_review_and_another_folder(self):
        other = tempfile.mkdtemp(dir=os.path.expanduser("~"))
        self.addCleanup(shutil.rmtree, other)
        self.reviewed()
        self.out("echo new > /shared/r/new.txt")
        token, changes = self.changes()
        self.box.remove_folder(self.cid, "r", confirmed=True)
        self.box.add_folder(self.cid, other, "review", name="r")
        with self.assertRaises(SandboxError):
            self.box.review_finish(self.cid, "r", token, [changes["new.txt"][1]], True)
        self.assertEqual(os.listdir(other), [])

    def test_git_history_is_not_lost_without_a_question(self):
        git = "git -c user.name=a -c user.email=a@b "
        for n, what in enumerate((git + "commit -qam two", "git checkout -q --detach && " + git + "commit -qam two", git + "stash -q", "git tag mark")):
            with self.subTest(what):
                live = self.live + "/%d" % n
                os.mkdir(live)
                subprocess.run("git init -q; echo 1 > a; git add a; %scommit -qm one" % git, shell=True, cwd=live, check=True, capture_output=True)
                self.box.add_folder(self.cid, live, "review", name="g%d" % n)
                self.out("cd /shared/g%d && git config --global --add safe.directory '*'; echo 2 > a; %s; git checkout -q HEAD~0 2>/dev/null; echo 1 > a" % (n, what))
                with self.assertRaises(NeedsConfirmation):
                    self.box.remove_folder(self.cid, "g%d" % n)

    def test_a_very_long_list_of_changes(self):
        self.reviewed()
        self.out("cd /shared/r && python3 -c \"\nimport os\nfor i in range(60): os.mkdir('d' * 60); os.chdir('d' * 60)\nfor i in range(9000): open('f' * 200 + str(i), 'w').close()\"")
        listed = self.box._ask_root("review-list", self.cid, "r", "0")
        self.assertLess(len(listed), 22 << 20)
        self.assertIn(b'"more"', listed[-60:])
        self.assertEqual(list(self.box.note_changes(self.cid)), ["r"])

    def test_a_disk_is_mounted_once(self):
        for _ in range(12):
            self.box._root("disk-up", self.cid, "workspace", 64)
            self.box._root("disk-down", self.cid, "workspace")
            all_ = [threading.Thread(target=self.box._root, args=("disk-up", self.cid, "workspace", 64)) for _ in range(3)]
            [t.start() for t in all_]
            [t.join() for t in all_]
            with open("/proc/self/mountinfo") as f:
                self.assertEqual(f.read().count("/%s/workspace " % self.cid), 1)

    def test_a_list_of_files_does_not_bring_a_chat_back(self):
        self.box.start(self.cid)
        with self.box._lock(self.cid):
            t = threading.Thread(target=lambda: self.assertRaises(SandboxError, self.box.list_files, self.cid))
            self.box._root("hub-down", self.cid)
        self.box.delete(self.cid)
        t.start()
        t.join()
        self.assertFalse(os.path.exists(self.box._dir(self.cid)))


if __name__ == "__main__":
    unittest.main()
