"""What Qubane does outside its page, with stand-ins for the desktop and for Windows."""

import base64
import contextlib
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from qubane import desktop, server
from tests.test_chat import Base

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASK = ("tool", "ask_user", {"question": "Which?", "choices": [{"label": "A"}, {"label": "B"}]})


class Notices(Base):
    def setUp(self):
        super().setUp()
        self.desktop = self.engine.desktop = desktop.Desktop(self.engine, "http://localhost:1/#key=k")
        self.settings.notify = True
        self.shown = []
        for name in ("GATHER", "GAP"):
            self.enterContext(mock.patch.object(desktop, name, 0.05))
        self.enterContext(mock.patch.object(desktop, "tell", side_effect=lambda *what: self.shown.append(what)))

    def after(self, seconds=0.4):
        time.sleep(seconds)
        shown, self.shown[:] = list(self.shown), []
        return shown

    def test_done(self):
        self.engine.edit(self.cid, title="My chat")
        self.say("Hello")
        self.assertEqual(self.after(), [("My chat", "Done", "http://localhost:1/#key=k&chat=" + self.cid)])
        self.settings.notify = False
        self.say("Again")
        self.assertEqual(self.after(), [])

    def test_a_question(self):
        self.claude.script[:] = [[ASK], [("text", "ok")]]
        self.run_.send("Go")
        self.wait("waiting")
        self.assertEqual([t for _, t, _ in self.after()], ["Needs your answer"])
        self.run_.choose(self.box.store.items(self.cid)[-1]["id"], 0)
        self.wait()
        self.assertEqual([t for _, t, _ in self.after()], ["Done"])

    def test_an_answer_that_came_at_once(self):
        """Nothing needs you any more when the notice would come."""
        self.claude.script[:] = [[ASK], [("tool", "shell", {"command": "nap 1"})], [("text", "ok")]]
        with mock.patch.object(desktop, "GATHER", 0.5):
            self.run_.send("Go")
            self.wait("waiting")
            self.run_.choose(self.box.store.items(self.cid)[-1]["id"], 0)
            self.assertEqual(self.after(0.8), [])
        self.wait()

    def test_an_error(self):
        self.say("Go", [("error", 400, "invalid_request_error", "no")])
        self.assertEqual(self.kinds()[-1][0], "error")
        self.assertEqual([t for _, t, _ in self.after()], ["Stopped with an error"])

    def test_not_when_you_stopped_it(self):
        self.claude.script[:] = [[("tool", "shell", {"command": "long"})]]
        self.run_.send("Go")
        self.wait("tool")
        self.run_.stop()
        self.wait()
        self.assertEqual(self.after(), [])

    def test_persistent_mode_only_at_its_end(self):
        self.engine.edit(self.cid, persistent=True)
        self.say("Go", [("text", "a part")], [("text", "more")], [("tool", "finish", {"summary": "all"})])
        self.assertEqual([t for _, t, _ in self.after()], ["Done"])

    def test_a_subagent(self):
        """Only the chat itself says something, and only once its subagents are done too."""
        self.claude.script[:] = [[("tool", "spawn_agent", {"task": "look", "description": "look"})], [("text", "I wait")]]
        self.run_.send("Go")
        end = time.time() + 15
        while time.time() < end and (self.run_.state != "idle" or self.run_.team.active() or self.run_.pending()):
            time.sleep(0.02)
        shown = self.after()
        self.assertEqual({a.rpartition("=")[2] for _, _, a in shown}, {self.cid})
        self.assertEqual({t for _, t, _ in shown}, {"Done"})
        with mock.patch.object(self.run_.team, "active", return_value=[mock.MagicMock(cid="x", title="t", state="starting")]):
            self.say("Go on")
            self.assertEqual(self.after(), [])

    def test_only_when_nobody_looks(self):
        with self.desktop.window("a", False), self.desktop.window("b", True):
            self.say("One")
            self.assertEqual(self.after(), [])
            self.desktop.look("b", False)
            self.say("Two")
            self.assertEqual(len(self.after()), 1)
            self.desktop.look("a", True)
            self.say("Three")
            self.assertEqual(self.after(), [])
        self.say("Four")  # both are closed
        self.assertEqual(len(self.after()), 1)

    def test_a_window_that_connects_anew(self):
        """The new stream begins before Qubane notices that the old one ended."""
        old, new = self.desktop.window("a", True), self.desktop.window("a", True)
        old.__enter__(), new.__enter__()
        old.__exit__(None, None, None)
        self.assertTrue(self.desktop.seen())
        new.__exit__(None, None, None)
        self.assertFalse(self.desktop.seen())
        self.desktop.look("a", True)  # said late, by a window that is gone
        self.assertFalse(self.desktop.seen())

    def test_several_at_once(self):
        more = [self.engine.create() for _ in range(4)]
        for n, cid in enumerate(more):
            self.engine.edit(cid, title="Chat %d" % n)
            self.engine.run(cid)
        with mock.patch.object(desktop, "GATHER", 0.3):
            for cid in more[:3]:
                self.desktop.tell(cid, "done")
            self.engine.run(more[3]).state = "waiting"
            self.desktop.tell(more[3], "asks")
            shown = self.after(0.6)
        self.assertEqual(shown, [("Qubane", "Chat 3: Needs your answer\nChat 0: Done\nChat 1: Done\nand 1 more", "http://localhost:1/#key=k&chat=" + more[3])])

    def test_a_chat_that_is_gone(self):
        with mock.patch.object(desktop, "GATHER", 0.3):
            self.engine.run(self.cid)
            self.desktop.tell(self.cid, "done")
            self.engine.delete(self.cid)
            self.assertEqual(self.after(0.6), [])

    def test_titles(self):
        self.assertEqual(desktop.short("a\0b\n\x1bc"), "a b c")
        self.assertEqual(len(desktop.short("x" * 200)), 60)


class Native(unittest.TestCase):
    """How a notice gets out. The titles are of the kind that would do harm if anything ran or read them."""
    TITLE = "--help $(touch x) `id` '; calc.exe; \" <b>&amp;"

    def folder(self, **programs):
        where = tempfile.mkdtemp()
        for name, text in programs.items():
            path = os.path.join(where, name.replace("_", "-"))
            with open(path, "w") as f:
                f.write("#!%s\n%s" % (sys.executable, text))
            os.chmod(path, 0o755)
        self.enterContext(mock.patch.dict(os.environ, {"PATH": where, "OUT": where + "/out"}))
        return where

    def read(self, path):
        end = time.time() + 10
        while time.time() < end:
            with contextlib.suppress(OSError, ValueError), open(path) as f:
                return json.load(f)
            time.sleep(0.02)
        self.fail("nothing was written")

    def test_linux(self):
        where = self.folder(notify_send='import json, os, sys\nif "--help" in sys.argv[1:sys.argv.index("--") if "--" in sys.argv else None]: print("--action"); sys.exit()\n'
                            'json.dump(sys.argv[1:], open(os.environ["OUT"] + "~", "w")); os.rename(os.environ["OUT"] + "~", os.environ["OUT"]); print("default")')
        opened = threading.Event()
        with mock.patch.object(desktop.windows, "here", return_value=False), mock.patch.object(server, "open_in_windows", side_effect=lambda *a, **k: opened.set()) as page:
            desktop.tell(self.TITLE, "<i>Chat</i> C:\\new: Done", "http://x/")
            said = self.read(where + "/out")
            self.assertTrue(opened.wait(10))
        self.assertEqual(said[said.index("--"):], ["--", self.TITLE, "&lt;i&gt;Chat&lt;/i&gt; C:\\\\new: Done"])
        self.assertIn("--action=default=Open", said)
        page.assert_called_once_with("http://x/", page=True)

    def test_windows_without_the_icon(self):
        where = self.folder(**{"powershell.exe": 'import json, os, sys\njson.dump([sys.argv[1:], {k: v for k, v in os.environ.items() if k.startswith(("QUBANE", "WSLENV"))}], open(os.environ["OUT"] + "~", "w")); os.rename(os.environ["OUT"] + "~", os.environ["OUT"])'})
        with mock.patch.object(desktop.windows, "here", return_value=True):
            desktop.tell(self.TITLE, "Done", "http://x/#key=k")
            arguments, env = self.read(where + "/out")
        script = base64.b64decode(arguments[arguments.index("-EncodedCommand") + 1]).decode("utf-16-le")
        self.assertEqual(script, desktop.TELL)
        self.assertNotIn("calc", " ".join(arguments))
        self.assertEqual((env["QUBANE_TITLE"], env["QUBANE_PAGE"]), (self.TITLE, "http://x/#key=k"))
        self.assertTrue(all(name in env["WSLENV"] for name in env if name != "WSLENV" and name in ("QUBANE_TITLE", "QUBANE_TEXT", "QUBANE_PAGE", "QUBANE_ICON")))

    def test_what_is_offered(self):
        engine = mock.Mock()
        offered = lambda: desktop.Desktop(engine, "").shown()
        with mock.patch.object(desktop.windows, "here", return_value=True):
            self.assertEqual(offered(), {"system": "windows", "starts": False, "tells": True})  # your own Ubuntu in WSL
            with mock.patch.object(desktop, "tray", mock.Mock()):
                self.assertTrue(offered()["starts"])
        with mock.patch.object(desktop.windows, "here", return_value=False), mock.patch.object(desktop, "COMMAND", sys.executable):
            with mock.patch.dict(os.environ, {"DISPLAY": "", "WAYLAND_DISPLAY": ""}):
                self.assertEqual(offered(), {"system": "", "starts": False, "tells": False})
            self.folder()
            with mock.patch.dict(os.environ, {"DISPLAY": ":0"}):
                self.assertEqual(offered(), {"system": "linux", "starts": True, "tells": False})


class Start(unittest.TestCase):
    def test_the_file_on_linux(self):
        where = tempfile.mkdtemp()
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": where, "DISPLAY": ":0"}), mock.patch.object(desktop, "COMMAND", sys.executable), mock.patch.object(desktop.windows, "here", return_value=False):
            path = where + "/autostart/qubane.desktop"
            self.assertFalse(desktop.autostart())
            self.assertFalse(desktop.autostart(False))
            self.assertTrue(desktop.autostart(True))
            with open(path) as f:
                self.assertIn("Exec=%s tray --anyway --quiet\n" % sys.executable, f.read())
            with open(path, "a") as f:
                f.write("X-GNOME-Autostart-enabled = false\n")
            self.assertFalse(desktop.autostart())
            self.assertTrue(desktop.autostart(True))
            self.assertFalse(desktop.autostart(False))
            self.assertFalse(os.path.exists(path))
        with mock.patch.object(desktop.windows, "here", return_value=True), self.assertRaises(ValueError):
            desktop.autostart()


class Lines(unittest.TestCase):
    """What the program with the icon and Qubane say to each other."""

    def begin(self, code):
        p = subprocess.Popen([sys.executable, "-c", "import signal, sys, threading, time\nfrom qubane import desktop\ndesktop.attach()\n" + code], cwd=HERE, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: (p.kill(), p.wait(), p.stdout.close(), p.stderr.close(), p.stdin.close()))
        return p

    CLOSING = "signal.signal(signal.SIGTERM, lambda *_: (desktop.tray.say(type='closed'), sys.exit(3)))\ndesktop.tray.say(type='ready', address='x')\n"

    def test_quit_and_the_end_of_the_input(self):
        for word in (b"quit\r\n", b"\xef\xbb\xbfquit\n", b""):
            p = self.begin(self.CLOSING + "time.sleep(20)")
            self.assertEqual(json.loads(p.stdout.readline()), {"type": "ready", "address": "x"})
            if word:
                p.stdin.write(word)
                p.stdin.flush()
            else:
                p.stdin.close()
            self.assertEqual(json.loads(p.stdout.readline()), {"type": "closed"})
            self.assertEqual(p.wait(10), 3)

    def test_a_signal_while_it_speaks(self):
        p = self.begin(self.CLOSING + "with desktop.tray.saying: desktop.end(); time.sleep(20)")
        self.assertEqual([json.loads(p.stdout.readline())["type"] for _ in range(2)], ["ready", "closed"])
        self.assertEqual(p.wait(10), 3)

    def test_nothing_else_gets_between(self):
        """What Qubane prints, and the programs it starts, don't use these lines."""
        p = self.begin("import subprocess\nprint('noise', flush=True)\nprint(repr(subprocess.run('cat; echo more', shell=True).returncode), flush=True)\ndesktop.tray.say(type='tell', title='\\u00fc\\U0001f600\\n')\ntime.sleep(20)")
        self.assertEqual(p.stdout.readline(), b'{"type": "tell", "title": "\\u00fc\\ud83d\\ude00\\n"}\n')

    def test_starting_with_windows(self):
        p = self.begin("desktop.windows.here = lambda: True\ndesktop.tray.say(got=desktop.autostart(True))\ndesktop.tray.say(got=desktop.autostart())\ntime.sleep(20)")
        for asked, answer in ((True, b"autostart on\r\n"), (None, b"autostart off\r\n")):
            self.assertEqual(json.loads(p.stdout.readline()), {"type": "autostart", "on": asked})
            p.stdin.write(answer)
            p.stdin.flush()
            self.assertEqual(json.loads(p.stdout.readline()), {"got": answer == b"autostart on\r\n"})


class Program(unittest.TestCase):
    """The whole program, as the icon starts it. A stand-in for Docker says that all is well."""

    def begin(self, data):
        where = tempfile.mkdtemp()
        with open(where + "/docker", "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(where + "/docker", 0o755)
        p = subprocess.Popen([sys.executable, "-m", "qubane", "web", "--tray"], cwd=HERE, env=dict(os.environ, QUBANE_DATA=data, PATH=where + ":" + os.environ["PATH"]), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (p.kill(), p.wait(), p.stdout.close(), p.stdin.close()))
        return p

    def data(self, port):
        data = tempfile.mkdtemp()
        with open(data + "/settings.json", "w") as f:
            json.dump({"web_port": port}, f)
        return data

    def test_it_runs_and_ends(self):
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        data = self.data(port)
        p = self.begin(data)
        ready = json.loads(p.stdout.readline())
        self.assertEqual((ready["type"], ready["address"].split("#")[0]), ("ready", "http://localhost:%d/" % port))
        second = self.begin(data)
        self.assertEqual(json.loads(second.stdout.readline()), dict(ready, type="elsewhere"))
        self.assertEqual(second.wait(10), 0)
        with open(data + "/locks/web") as f:
            self.assertEqual(int(f.read()), p.pid)
        p.stdin.close()  # the icon was killed
        self.assertEqual(p.wait(30), 130)

    def test_the_reason_when_it_cannot_start(self):
        p = self.begin(self.data("many"))
        said = json.loads(p.stdout.readline())
        self.assertEqual((said["type"], "web_port" in said["why"], p.wait(10)), ("failed", True, 1))


class Page(Base):
    def setUp(self):
        super().setUp()
        self.app = server.App(self.box)
        self.server = server.Server(("127.0.0.1", 0), type("H", (server.Handler,), {"app": self.app}))
        self.app.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))

    def ask(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.app.port, timeout=10)
        c.request(method, path, body and json.dumps(body), {"Host": "localhost:%d" % self.app.port, "X-Qubane-Key": self.app.key, "Content-Type": "application/json"})
        self.addCleanup(c.close)
        return c.getresponse()

    def test_which_windows_are_seen(self):
        r = self.ask("GET", "/api/events?window=w1&seen=1")
        r.readline()
        self.assertTrue(self.app.desktop.seen())
        self.assertEqual(self.ask("POST", "/api/seen", {"window": "w1", "seen": False}).status, 200)
        self.assertFalse(self.app.desktop.seen())
        self.ask("POST", "/api/seen", {"window": "w1", "seen": True})
        self.assertTrue(self.app.desktop.seen())
        r.close()
        end = time.time() + 10
        while self.app.desktop.seen() and time.time() < end:
            self.app.engine.bus.send({"type": "test"})
            time.sleep(0.05)
        self.assertFalse(self.app.desktop.seen())

    def test_the_settings(self):
        state = json.loads(self.ask("PATCH", "/api/settings", {"notify": True}).read())
        self.assertTrue(state["settings"]["notify"] and "system" in state["desktop"])
        with mock.patch.object(desktop, "autostart", side_effect=[True, False]) as start:
            self.assertEqual(json.loads(self.ask("GET", "/api/autostart").read()), {"on": True})
            self.assertEqual(json.loads(self.ask("POST", "/api/autostart", {"on": False}).read()), {"on": False})
            self.assertEqual([c.args for c in start.call_args_list], [(), (False,)])
        with mock.patch.object(desktop, "can_start", return_value=False):
            self.assertEqual(self.ask("GET", "/api/autostart").status, 400)


class Script(unittest.TestCase):
    def test_what_powershell_5_does_not_have(self):
        with open(os.path.join(HERE, "tray.ps1"), "rb") as f:
            text = f.read().decode("ascii")
        self.assertIsNone(re.search(r"\?|&&|\|\||-AsHashtable|\.ArgumentList|-Parallel", text))

    def test_paths_from_linux(self):
        """They are in UTF-8, which PowerShell 5.1 has to be told. The script itself has no letters that depend on it."""
        with open(os.path.join(HERE, "install.ps1"), "rb") as f:
            text = f.read().decode("ascii")
        run = text[text.index("function Run("):text.index("function Get-LinuxPath")]
        self.assertLess(run.index("[Console]::OutputEncoding = [Text.Encoding]::UTF8"), run.index("& $program @arguments"))
        self.assertIn("finally { $ErrorActionPreference = $before; try { [Console]::OutputEncoding = $letters }", run)

    def test_the_icons_are_there(self):
        """install.ps1 puts them next to tray.ps1, from the files of the page."""
        with open(os.path.join(HERE, "install.ps1")) as f:
            copied = dict(re.findall(r"@\('([\w-]+\.ico)', '([\w-]+\.ico)'\)", f.read()))
        with open(os.path.join(HERE, "tray.ps1")) as f:
            self.assertEqual(set(re.findall(r"'([\w-]+\.ico)'", f.read())), set(copied.values()))
        for name in copied:
            with open(os.path.join(HERE, "qubane", "web", name), "rb") as f:
                self.assertEqual(f.read(4), b"\0\0\1\0", name)

    def test_the_words_are_the_same(self):
        with open(os.path.join(HERE, "tray.ps1")) as f:
            text = f.read()
        for word in ("ready", "elsewhere", "tell", "autostart", "failed"):
            self.assertIn("-eq '%s'" % word, text)


if __name__ == "__main__":
    unittest.main()
