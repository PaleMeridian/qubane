"""Paths, settings, storage and output, without Docker."""


import argparse
import concurrent.futures
import contextlib
import os
import socket
import tempfile
import unittest
from unittest import mock

from qubane import __main__ as cli
from qubane import paths, places, store
from qubane.sandbox import Output, SandboxError
from qubane.settings import Settings
from qubane.store import Store


class Paths(unittest.TestCase):
    def setUp(self):
        self.drive = os.path.realpath(tempfile.mkdtemp())
        os.makedirs(self.drive + "/Projects/My Site")
        os.makedirs(self.drive + "/a;b")
        os.symlink(self.drive + "/Projects", self.drive + "/shortcut")
        self.drives = {self.drive: "C"}

    def resolve(self, text):
        f = paths.resolve(text, self.drives)
        return f.kind, f.path

    def test_windows_paths(self):
        want = ("windows", "C:\\Projects\\My Site")
        for text in ('C:\\Projects\\My Site', '"C:\\Projects\\My Site"', "c:/Projects/My Site/", "C:\\Projects\\x\\..\\My Site",
                     self.drive + "/Projects/My Site"):
            self.assertEqual(self.resolve(text), want, text)
        self.assertEqual(self.resolve("C:\\shortcut\\My Site"), want)  # the real place, not the link
        self.assertEqual(self.resolve("C:"), ("windows", "C:\\"))
        self.assertEqual(self.resolve("D:\\elsewhere"), ("windows", "D:\\elsewhere"))  # not mounted in WSL

    def test_names_that_look_like_something_around_a_path(self):
        names = ["notes", "notes ", "'notes'", "notes\u200e"]
        for name in names:
            os.makedirs(self.drive + "/linux/" + name)
        for f in places.inside(self.drive + "/linux", "/srv/qubane")["folders"]:
            self.assertEqual(paths.resolve(f["path"], {}).path, f["path"])
        self.assertEqual(paths.resolve(' "%s/linux/notes" ' % self.drive, {}).path, self.drive + "/linux/notes")

    def test_browsing(self):
        for p in ("Users/Sam/Desktop", "Users/Sam/OneDrive/Documents/Invoices", "Users/Public/Desktop", "Users/Sam/Downloads", "$Recycle.Bin", ".hidden", "Projects/10 b", "Projects/2 a"):
            os.makedirs(self.drive + "/" + p)
        said = "\ufeffC:\\Users\\Sam\\Desktop\r\nC:\\Users\\Sam\\OneDrive\\Documents\r\nC:\\Users\\Sam\r\nC:\\Users\\Sam\\Downloads\r\n".encode()
        run = mock.Mock(return_value=mock.Mock(stdout=said))
        with mock.patch("qubane.paths.drive_mounts", return_value=self.drives), mock.patch("subprocess.run", run), mock.patch.dict(os.environ, WSL_DISTRO_NAME="Ubuntu"):
            for n in range(2):
                places.known = None
                self.assertEqual([(p["name"], p["path"]) for p in places.begin()], [("Desktop", "C:\\Users\\Sam\\Desktop"), ("Documents", "C:\\Users\\Sam\\" + ("Documents" if n else "OneDrive\\Documents")), ("Downloads", "C:\\Users\\Sam\\Downloads"),
                                                                                    ("Sam", "C:\\Users\\Sam"), ("C:", "C:\\"), ("Ubuntu", os.path.realpath(os.path.expanduser("~")))])
                run.side_effect = OSError  # Windows can't be asked
                os.makedirs(self.drive + "/Users/Sam/Documents", exist_ok=True)
            places.known = None
            r = places.inside("C:\\", "/srv/qubane")
            self.assertEqual(([s["name"] for s in r["steps"]], [f["path"] for f in r["folders"]]), (["C:"], ["C:\\a;b", "C:\\Projects", "C:\\shortcut", "C:\\Users"]))
            r = places.inside("C:\\Projects", "/srv/qubane")
            self.assertEqual((r["path"], [s["path"] for s in r["steps"]], [f["name"] for f in r["folders"]]), ("C:\\Projects", ["C:\\", "C:\\Projects"], ["2 a", "10 b", "My Site"]))
            with self.assertRaisesRegex(paths.PathProblem, "isn't mounted"):
                places.inside("D:\\x", "/srv/qubane")
        top = [f["path"] for f in places.inside("/", "/srv/qubane")["folders"]]
        self.assertTrue("/home" in top and not {"/proc", "/sys", "/dev"} & set(top), top)
        self.assertEqual([s["path"] for s in places.inside("/usr/share", "/srv/qubane")["steps"]], ["/", "/usr", "/usr/share"])

    def test_wsl_share_path(self):
        with mock.patch.dict(os.environ, WSL_DISTRO_NAME="Ubuntu"):
            self.assertEqual(self.resolve("\\\\wsl$\\ubuntu\\usr\\share"), ("linux", "/usr/share"))
            with self.assertRaisesRegex(paths.PathProblem, "another WSL distro"):
                self.resolve("\\\\wsl.localhost\\Debian\\usr")

    def test_bad_paths(self):
        for text in ("", "relative/folder", "/no/such/folder", "C:\\missing", "\\\\server\\share", "a\nb"):
            with self.assertRaises(paths.PathProblem, msg=text):
                self.resolve(text)
        for text in ("C:Projectsmy-site", "c:x"):  # what bash leaves of a path without quotes
            with self.assertRaisesRegex(paths.PathProblem, "quotes"):
                self.resolve(text)
        for text in ("C:\\a;b", "D:\\a;b"):
            with self.assertRaisesRegex(paths.PathProblem, "semicolon"):
                self.resolve(text)

    def test_risk(self):
        home, data = os.path.realpath(os.path.expanduser("~")), "/srv/qubane"
        level = lambda kind, path: paths.risk(paths.Folder(kind, path), data)[0]
        for path in ("C:\\", "C:\\Users", "C:\\Users\\me", "c:\\users\\me\\AppData\\Roaming", "C:\\Windows\\System32", "C:\\Program Files (x86)\\x",
                     "C:\\Users\\me\\.ssh", "C:\\Users\\me\\.AWS\\x", "D:\\backup\\.gnupg", "C:\\PROGRA~1"):
            self.assertEqual(level("windows", path), "broad", path)
        for path in ("C:\\Projects", "C:\\Users\\me\\Documents\\site", "D:\\work"):
            self.assertIsNone(level("windows", path), path)
        for path in ("/", "/home", home, "/srv", "/etc/ssl", home + "/.ssh", home + "/work/.config", home + "/.local/share/keyrings", home + "/.cargo"):
            self.assertEqual(level("linux", path), "broad", path)
        for path in ("/run", "/run/docker", "/proc/1", "/var/lib/docker/x", data, data + "/chats", "/mnt/wslg/distro", "/mnt/wsl"):
            self.assertEqual(level("linux", path), "never", path)
        self.assertIsNone(level("linux", "/srv/other"))
        said = lambda path: paths.risk(paths.Folder("linux", path), home + "/qubane")[1]
        self.assertIn("Qubane's own keys and all your chats", said(home))
        self.assertIn("Qubane's own keys", said("/"))
        self.assertNotIn("Qubane", said("/etc"))

    def test_warnings(self):
        folder = tempfile.mkdtemp()
        self.assertEqual(paths.warnings(paths.Folder("linux", folder), True), [])
        os.makedirs(folder + "/.git")
        os.makedirs(folder + "/deep/er")
        self.assertEqual(len(paths.warnings(paths.Folder("linux", folder), True)), 1)
        self.assertEqual([len(paths.warnings(paths.Folder("linux", folder + "/.git"), w)) for w in (True, False)], [1, 0])
        self.assertEqual(paths.warnings(paths.Folder("linux", folder), False), [])
        with contextlib.closing(socket.socket(socket.AF_UNIX)) as s:
            s.bind(folder + "/deep/er/live.sock")
            self.assertIn("live.sock", paths.warnings(paths.Folder("linux", folder), False)[0])

    def test_names(self):
        self.assertEqual(paths.safe_name("My Site!"), "My-Site")
        self.assertEqual(paths.safe_name("Ünï côde"), "Uni-code")
        self.assertEqual(paths.safe_name("Мой"), "folder")
        self.assertEqual(paths.safe_name("a", ["A", "a-2"]), "a-3")

    def test_output(self):
        o = Output(10)
        for part in ("abc", "defgh", "ijklmnop"):
            o.add(part)
        self.assertEqual((o.head, o.tail, o.omitted), ("abcde", "lmnop", 6))


class Remembering(unittest.TestCase):
    def setUp(self):
        self.data = tempfile.mkdtemp()

    def test_settings(self):
        self.assertEqual(Settings(self.data).max_processes, 2048)
        for text, problem in (('{"cpus": 2,}', "settings.json can't be read"), ('{"cpus": "2"}', "cpus .* must be a number"), ('{"cpu": 2}', "isn't a setting"),
                              ('{"dns": ["router"]}', "list of addresses"), ('{"max_processes": 0}', "above 0"), ('[]', "between"), ('{"workspace_mb": 1.5}', "whole")):
            with open(self.data + "/settings.json", "w") as f:
                f.write(text)
            with self.assertRaisesRegex(ValueError, problem, msg=text):
                Settings(self.data)
        with open(self.data + "/settings.json", "w") as f:
            f.write('{"expire_days": 0, "cpus": 1.5, "block": ["203.0.113.0/24"]}')
        self.assertEqual(Settings(self.data).expire_days, 0)

    def test_database_of_another_version(self):
        old = Store(self.data)
        cid = old.new_chat("Old")
        before = store.FIRST + len(store.STEPS)
        with mock.patch.object(store, "STEPS", store.STEPS + ["ALTER TABLE chats ADD COLUMN colour TEXT NOT NULL DEFAULT 'red'"]):
            self.assertEqual(Store(self.data).chat(cid)["colour"], "red")
            self.assertEqual(len(Store(self.data).chats()), 1)  # not added twice
            with tempfile.TemporaryDirectory() as new:
                self.assertEqual(Store(new).chat(Store(new).new_chat("New"))["colour"], "red")
        with self.assertRaisesRegex(ValueError, "newer version"):
            Store(self.data)
        os.replace(self.data + "/qubane.db.%d" % before, self.data + "/qubane.db")  # the way back
        self.assertEqual(Store(self.data).chat(cid)["title"], "Old")

    def test_a_database_of_1_0(self):
        """Its chats stay, a copy lies beside it, and what replies cost is counted from now on."""
        cid = "0ld0ld00"
        with mock.patch.object(store, "STEPS", []):
            with Store(self.data).db() as db:
                for chat, used in ((cid, 9), ("quiet000", 8)):
                    db.execute("INSERT INTO chats (id, title, created, used) VALUES (?, 'Old', 1, ?)", (chat, used))
                for kind, at in (("user", 3), ("text", 4), ("notice", 7)):
                    db.execute("INSERT INTO items (chat, kind, data, created) VALUES (?, ?, '{}', ?)", (cid, kind, at))
            Store(self.data).spend(cid, 0, 1.5)
        now = Store(self.data)
        self.assertEqual((now.chat(cid)["title"], now.chat(cid)["halted"], now.cost(cid), now.paid("anthropic", "")), ("Old", 0, 1.5, 0))
        self.assertEqual([(c["id"], c["talked"]) for c in now.chats()], [(cid, 4), ("quiet000", 1)])  # their last message
        with now.db() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 16)
        with mock.patch.object(store, "STEPS", []):  # the way back
            os.replace(self.data + "/qubane.db.12", self.data + "/qubane.db")
            self.assertEqual(Store(self.data).chat(cid)["title"], "Old")

    def test_what_is_paid_at_the_same_moment(self):
        s = Store(self.data)
        with concurrent.futures.ThreadPoolExecutor(8) as at_once:
            list(at_once.map(lambda n: s.pay("openai" if n % 4 == 0 else "anthropic", "2026-12-%d" % (30 + n % 2), 0.25), range(40)))
        self.assertEqual([s.paid("anthropic", day) for day in ("2026-12-01", "2026-12-31", "2027-01-01")], [7.5, 5, 0])
        self.assertEqual(s.paid("openai", "2026-12-30"), 2.5)

    def test_finding_a_chat(self):
        store = Store(self.data)
        with store.db() as db:
            db.executemany("INSERT INTO chats (id, title, created, used) VALUES (?, ?, 1, 1)", [("1abc0000", "Site"), ("2abc0000", "1"), ("3abc0000", "same"), ("4abc0000", "Same")])
        box = argparse.Namespace(store=store)
        self.assertEqual(cli.find(box, "1"), "2abc0000")  # the title, not the start of another chat's ID
        self.assertEqual(cli.find(box, "1abc"), "1abc0000")
        for text in ("", "1ab", "same", "zzzz"):
            with self.assertRaises(SandboxError, msg=text):
                cli.find(box, text)


if __name__ == "__main__":
    unittest.main()
