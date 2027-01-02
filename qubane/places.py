"""For the window in which you choose a folder to share: where to begin, and what folders there are.

Only the page gets this. The model never sees these names: it only hears of a folder when you share it."""

import contextlib
import ntpath
import os
import re
import subprocess
import threading

from . import paths

MOST = 1000            # folders shown in one place
HIDDEN = re.compile(r"^(\.|\$|system volume information$|recovery$|config\.msi$|msocache$)", re.I)
ASK = "[Console]::OutputEncoding = [Text.Encoding]::UTF8; foreach ($n in 'Desktop','MyDocuments','UserProfile') { [Environment]::GetFolderPath($n) }; " \
      "(New-Object -ComObject Shell.Application).NameSpace('shell:Downloads').Self.Path"

known, asking = None, threading.Lock()  # what Windows said about the user's own folders


def ask_windows():
    """[desktop, documents, home, downloads] of the Windows user, where they really are: OneDrive likes to move them."""
    for program in ("powershell.exe", "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            r = subprocess.run([program, "-NoProfile", "-NonInteractive", "-Command", ASK], capture_output=True, timeout=20, stdin=subprocess.DEVNULL, cwd="/")
            found = [line.strip().lstrip("\ufeff") for line in r.stdout.decode("utf-8", "replace").splitlines()]
            if len(found) >= 3 and all(re.match(r"[A-Za-z]:\\", p) for p in found if p):
                return (found + [""])[:4]
    return []


def windows_folders(drives):
    global known
    if not drives:
        return []
    with asking:
        if known is None:
            known = ask_windows()
        if known:
            return known
    for where in drives:  # Windows can't be asked, so look who lives there
        with contextlib.suppress(OSError):
            homes = [n for n in os.listdir(where + "/Users") if n.lower() not in ("public", "default", "default user", "all users") and os.path.isdir("%s/Users/%s/Desktop" % (where, n))]
            if len(homes) == 1:
                home = "%s:\\Users\\%s" % (drives[where], homes[0])
                return [home + "\\Desktop", home + "\\Documents", home, home + "\\Downloads"]
    return []


def seen(path, drives):
    """Where this program sees a folder, or None for a drive that isn't mounted in WSL."""
    if not re.match(r"[A-Za-z]:", path):
        return path
    return next((os.path.join(where, path[3:].replace("\\", "/")).rstrip("/") for where, letter in drives.items() if letter == path[0].upper()), None)


def begin():
    """The places on the left: [{"name", "path", "kind"}]. kind: folder, drive or linux."""
    drives, out = paths.drive_mounts(), []
    desktop, documents, home, downloads = (windows_folders(drives) + [""] * 4)[:4]
    for name, path in (("Desktop", desktop), ("Documents", documents), ("Downloads", downloads), (ntpath.basename(home), home)):
        place = path and seen(path, drives)
        if place and os.path.isdir(place):
            out.append({"name": name, "path": path, "kind": "folder"})
    out += [{"name": letter + ":", "path": letter + ":\\", "kind": "drive"} for letter in sorted(drives.values())]
    own = os.path.realpath(os.path.expanduser("~"))
    distro = os.environ.get("WSL_DISTRO_NAME", "")
    if not drives:
        out += [{"name": n, "path": os.path.join(own, n), "kind": "folder"} for n in ("Desktop", "Documents", "Downloads") if os.path.isdir(os.path.join(own, n))]
    return out + [{"name": distro if drives and distro else "Home", "path": own, "kind": "linux"}]


def order(name):
    """As people sort: 2 before 10, and small letters among the large ones."""
    return [(0, int(part), "") if part.isdecimal() else (1, 0, part) for part in re.split(r"(\d+)", name.casefold()) if part]


def inside(text, data):
    """What folders are in this one. Raises PathProblem."""
    drives = paths.drive_mounts()
    folder = paths.resolve(text, drives)
    path, windows = folder.path, folder.kind == "windows"
    place = seen(path, drives) if windows else path
    if place is None:
        raise paths.PathProblem("The drive %s isn't mounted in WSL, so its folders can't be shown. You can still type a path." % path[:2])
    join, found, cut = (ntpath if windows else os.path).join, [], False
    try:
        with os.scandir(place) as there:
            for e in there:
                if HIDDEN.search(e.name) or re.search(r"[\x00-\x1f\ud800-\udfff]", e.name):
                    continue
                with contextlib.suppress(OSError):  # such as a link that leads nowhere
                    if e.is_dir() and paths.risk(paths.Folder(folder.kind, join(path, e.name)), data)[0] != "never":
                        found.append(e.name)
                if len(found) > MOST:
                    cut = True
                    break
    except PermissionError:
        raise paths.PathProblem("Qubane isn't allowed to look into %s." % path)
    except OSError as e:
        raise paths.PathProblem("%s can't be opened: %s." % (path, e.strerror or e))
    names = path.rstrip("\\").split("\\") if windows else ["/"] + [p for p in path.split("/") if p]
    steps = [{"name": n, "path": "\\".join(names[:i + 1]) + ("\\" if i == 0 else "") if windows else "/" + "/".join(names[1:i + 1])} for i, n in enumerate(names)]
    return {"path": path, "steps": steps, "folders": [{"name": n, "path": join(path, n)} for n in sorted(found, key=order)[:MOST]], "cut": cut}
