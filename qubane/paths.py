"""Working out which real folder a path means, and how risky it is to share."""

import ntpath
import os
import re
import stat
import time
import unicodedata
import urllib.parse

WINDOWS_DRIVE = re.compile(r"^([A-Za-z]):(?:[\\/]|$)")
WSL_SHARE = re.compile(r"^[\\/]{2}wsl(?:\.localhost|\$)[\\/]([^\\/]+)(.*)$", re.I)
NEVER = ("/proc", "/sys", "/dev", "/run", "/var/run", "/var/lib/docker", "/var/lib/containerd",
         "/mnt/wsl", "/mnt/wslg")  # the last two reach into the whole distro and others
BROAD_LINUX = ("/", "/bin", "/boot", "/etc", "/home", "/lib", "/mnt", "/opt", "/root", "/sbin", "/usr", "/var")
BROAD_WINDOWS = re.compile(
    r"^[a-z]:\\(?:$|users$|users\\[^\\]+$|users\\[^\\]+\\appdata(?:\\|$)|windows(?:\\|$)|program files(?: \(x86\))?(?:\\|$)|programdata(?:\\|$))",
    re.I)
SECRET = {".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".config", ".claude", ".password-store",
          ".mozilla", ".thunderbird", ".cargo", "keyrings"}
MANY = "%s covers a lot more than one project, and may include saved passwords and keys."


class PathProblem(Exception):
    pass


class Folder:
    """A folder that can be shared: kind is "linux" or "windows", path is the real location."""

    def __init__(self, kind, path, linked=False):
        self.kind, self.path, self.linked = kind, path, linked  # linked: what was typed leads there through a link

    @property
    def base(self):
        name = ntpath.basename(self.path) if self.kind == "windows" else os.path.basename(self.path)
        return name or (self.path[0].upper() + "-drive" if self.kind == "windows" else "root")


def drive_mounts():
    """Windows drives as WSL has mounted them, for example {"/mnt/c": "C"}."""
    found = {}
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as f:
            for line in f:
                left, _, right = line.partition(" - ")
                where, kind = left.split(" ")[4], right.split(" ")
                match = re.fullmatch(r"/(?:[^/]+/)*([a-z])", where)
                if match and kind[0] in ("9p", "drvfs", "virtiofs") and not where.startswith("/run/qubane/"):
                    found[where] = match.group(1).upper()
    except OSError:
        pass
    return found


def resolve(text, drives=None):
    """Turn what was typed or pasted into a Folder, following links to the real location."""
    if re.match(r"/(?!/)[^\0\n]*\Z", text or "") and os.path.isdir(text):  # as it is: a name can end in a space, and there may be one without
        return from_linux(text, drive_mounts() if drives is None else drives, shown=text)
    text = re.sub("[\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", text or "")  # Windows adds invisible characters when you copy a path
    text = text.strip().strip('"').strip("'").strip()
    if re.match(r"file:///", text, re.I):
        text = urllib.parse.unquote(text[8:] if re.match(r"file:///[A-Za-z]:", text, re.I) else text[7:])
    if not text or "\0" in text or "\n" in text:
        raise PathProblem("That isn't a folder path.")
    drives = drive_mounts() if drives is None else drives
    share = WSL_SHARE.match(text)
    if share:
        distro = os.environ.get("WSL_DISTRO_NAME", "")
        if distro and share.group(1).lower() != distro.lower():
            raise PathProblem("That folder is in another WSL distro (%s)." % share.group(1))
        text = share.group(2).replace("\\", "/") or "/"
    if WINDOWS_DRIVE.match(text):
        path = ntpath.normpath(text if len(text) > 2 else text + "\\")
        path = path[0].upper() + path[1:]
        for where, letter in drives.items():
            if letter == path[0]:
                return from_linux(os.path.join(where, path[3:].replace("\\", "/")), drives, shown=path)
        return windows(path)  # drives not mounted in WSL: the mount itself checks that it exists
    if re.match(r"^[A-Za-z]:", text):
        raise PathProblem('That path has no \\ after the drive. It looks like C:\\Projects\\site. In a terminal, put quotes around it.')
    if text.startswith("\\\\") or text.startswith("//"):
        raise PathProblem("Network folders can't be shared.")
    if text.startswith("%"):
        raise PathProblem("Write the folder out in full, such as C:\\Users\\you\\Documents, instead of %s." % text.split("\\")[0])
    text = os.path.expanduser(text)
    if not os.path.isabs(text):
        raise PathProblem('Give the full path, such as "C:\\Projects\\site" or ~/projects/site.')
    return from_linux(text, drives, shown=text)


def windows(path, linked=False):
    bad = re.search(r"[,;]", path)
    if bad:
        raise PathProblem("Windows folders with a %s in their path can't be shared: %s" % ({",": "comma", ";": "semicolon"}[bad.group()], path))
    return Folder("windows", path, linked)


def from_linux(path, drives, shown):
    if not os.path.isdir(path):
        raise PathProblem("There is no folder at %s." % shown)
    real = os.path.realpath(path)
    linked = real != os.path.normpath(path)
    for where, letter in drives.items():
        if real == where or real.startswith(where + "/"):
            return windows(letter + ":\\" + real[len(where) + 1:].replace("/", "\\"), linked)
    return Folder("linux", real, linked)


def inside(path, folder):
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def of_chat(path, data):
    """(chat, "workspace" or "archive", the rest) when this is a folder on the disk of a chat, else None."""
    m = re.fullmatch(re.escape(data.rstrip("/")) + r"/chats/([a-z0-9]{6,32})/(workspace|archive)/files(/.*)?", path)
    return m and (m[1], m[2], m[3] or "")


def risk(folder, data):
    """(level, reason): "never" can't be shared, "broad" needs you to confirm, None is fine."""
    parts = [p.lower() for p in re.split(r"[\\/]", folder.path)]
    if folder.kind == "windows":
        # NAME~1 is an old short name, which could stand for any of the folders this looks for.
        if BROAD_WINDOWS.match(folder.path) or any(re.search(r"~\d", p) for p in parts):
            return "broad", MANY % folder.path
    else:
        if any(inside(folder.path, p) for p in NEVER):
            return "never", "%s belongs to the system and could give control of Docker or this machine." % folder.path
        if inside(folder.path, data) and not of_chat(folder.path, data):
            return "never", "%s is Qubane's own data. Of another chat, you can share the workspace and the archive." % folder.path
        home = os.path.realpath(os.path.expanduser("~"))
        if folder.path in BROAD_LINUX or any(inside(p, folder.path) for p in NEVER) or inside(home, folder.path) or inside(data, folder.path) or \
                any(inside(folder.path, p) for p in ("/etc", "/root", "/boot")):
            return "broad", MANY % folder.path + (" It also contains Qubane's own keys and all your chats." if inside(data, folder.path) else "")
    if SECRET & set(parts):
        return "broad", "%s may include saved passwords and keys." % folder.path
    return None, ""


def warnings(folder, writable, seconds=2.0):
    """Things worth knowing before sharing this folder. Only looks into folders in WSL, and not for long."""
    found = []
    where = folder.path
    if folder.kind == "windows":
        where = next((os.path.join(m, folder.path[3:].replace("\\", "/")) for m, d in drive_mounts().items() if d == folder.path[0]), None)
    if writable and where and (".git" in where.lower().split("/") or os.path.exists(os.path.join(where, ".git"))):
        found.append("This is a git repository. With write access, the model could add a git hook or change a script that then runs on "
                     "your PC. Look at changes before you commit or run anything there.")
    if folder.kind == "linux":
        end = time.monotonic() + seconds
        for top, folders, files in os.walk(where):
            for name in files:
                try:
                    if stat.S_ISSOCK(os.lstat(os.path.join(top, name)).st_mode):
                        found.append("%s is a live connection to a program in WSL. The model could use it, even when the folder is "
                                     "read-only." % os.path.join(top, name))
                        return found
                except OSError:
                    pass
            if time.monotonic() > end:
                break
    return found


def safe_name(text, taken=()):
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", plain).strip("-._")[:48] or "folder"
    result, n = name, 2
    while result.lower() in {t.lower() for t in taken}:
        result, n = "%s-%d" % (name, n), n + 1
    return result
