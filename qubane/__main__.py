"""The command line."""

import argparse
import contextlib
import errno
import fcntl
import logging
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time

from . import VERSION, desktop
from .antigravity import Antigravity
from .claude_code import ClaudeCode
from .sandbox import NeedsConfirmation, Sandbox, SandboxError
from .settings import Settings


def find(box, text):
    """A chat by its ID, its exact title, or the first 4 or more characters of its ID."""
    chats = box.store.chats()
    for hits in ([c for c in chats if c["id"] == text], [c for c in chats if c["title"].lower() == text.lower()],
                 [c for c in chats if len(text) >= 4 and c["id"].startswith(text)]):
        if len(hits) == 1:
            return hits[0]["id"]
        if hits:
            raise SandboxError("More than one chat is called %r. Use its ID instead: %s" % (text, ", ".join(c["id"] for c in hits)))
    raise SandboxError("There is no chat %r. See them all with: qubane list" % text)


def report(result):
    if result["stopped"]:
        print("Stopped programs that were using it: " + ", ".join(result["stopped"]))
    if result["restarted"]:
        print("The container had to be restarted.")


def started(box, cid):
    result = box.start(cid)
    if result["files_lost"]:
        print("This chat's old files were deleted, because it wasn't used for a while. It starts with an empty workspace.")
        box.told_files_lost(cid)
    for text in result["problems"]:
        print("Warning: " + text)


def build(box):
    """Build the images again, with the newest versions of the programs in them."""
    show = lambda line: print(line, end="", flush=True)
    box.images.build("base", show, fresh=True)
    if box.images.there("browser") is not None:
        box.images.build("browser", show)
    for kind in (Antigravity, ClaudeCode):
        program = kind(box.settings, box)
        if box._docker("image", "inspect", program.image, check=False).returncode == 0:
            program.build()
    print("Done. New chats use it.")


def wait_for_docker(box):
    """When the PC has just started, Docker may need a moment."""
    for n in range(60):
        try:
            if box._docker("info", check=False, timeout=20).returncode == 0:
                return
        except SandboxError:
            if not shutil.which("docker"):
                raise
        if n == 3:
            print("Waiting for Docker to start...", flush=True)
        time.sleep(1)
    raise SandboxError("Docker isn't running. Start it with: sudo service docker start")


def web(box, show):
    from .server import open_in_windows, serve, web_key
    port = box.settings.web_port

    def ready(address):
        if desktop.tray:
            return desktop.tray.say(type="ready", address=address)
        print("Qubane is running. Keep this window open, and press Ctrl+C to stop it.\n\n    %s\n" % address, flush=True)
        show_page(address)

    def show_page(address):
        if show and not open_in_windows(address, page=True)[0]:
            print("Your browser could not be opened from here. Open that address yourself.", flush=True)
    wait_for_docker(box)
    os.makedirs(os.path.join(box.settings.data, "themes"), exist_ok=True)
    logging.basicConfig(filename=os.path.join(box.settings.data, "qubane.log"), level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # Only one at a time: two would run the same chats.
    lock = open(os.path.join(box.settings.data, "locks", "web"), "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        address = "http://localhost:%d/#key=%s" % (port, web_key(box.settings.data))
        if desktop.tray:
            desktop.tray.say(type="elsewhere", address=address)
            return 0
        print("Qubane is already running:\n\n    %s\n" % address)
        show_page(address)
        return 0
    lock.truncate(0)
    lock.write("%d\n" % os.getpid())  # for the installer, which says how to end this one
    lock.flush()
    try:
        serve(box, ready)
    except OSError as e:
        if e.errno != errno.EADDRINUSE:
            raise
        raise SandboxError("Another program uses port %d. Choose another one: add \"web_port\": 1185 to %s" % (port, box.settings.file))
    return 0


def with_icon(box, show, anyway):
    from .tray import NoIcon, run
    try:
        return run(box.settings, show)
    except NoIcon as e:
        if not anyway:
            raise SandboxError(str(e))
    return web(box, show)


def tell_windows(text):
    """Show a message in Windows."""
    say = "Add-Type -AssemblyName System.Windows.Forms; [Windows.Forms.MessageBox]::Show($env:QUBANE_SAYS, 'Qubane') | Out-Null"
    for program in ("powershell.exe", "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"):
        with contextlib.suppress(OSError):
            return subprocess.run([program, "-NoProfile", "-Command", say], env=dict(os.environ, QUBANE_SAYS=text, WSLENV="QUBANE_SAYS"), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def parser():
    p = argparse.ArgumentParser(prog="qubane", description="One disposable container per chat, with only the folders you share.")
    p.add_argument("--version", action="version", version="Qubane " + VERSION)
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")

    def add(name, text, *args):
        c = sub.add_parser(name, help=text, description=text)
        for a in args:
            c.add_argument(a)
        return c

    c = add("web", "start Qubane's web page and open it in your browser")
    c.add_argument("--no-open", action="store_true", help="only print the address")
    c.add_argument("--tray", action="store_true", help=argparse.SUPPRESS)  # started by the program with the icon: see desktop.py
    c = add("tray", "the same on a Linux desktop, with an icon in the panel instead of a terminal")
    c.add_argument("--quiet", action="store_true", help="don't open the page")
    c.add_argument("--anyway", action="store_true", help="start Qubane without the icon when it can't be shown")
    add("new", "make a chat").add_argument("title", nargs="?", default="New chat")
    add("list", "show all chats and their folders")
    c = add("run", "run a command in a chat's container", "chat")
    c.add_argument("command", nargs=argparse.REMAINDER)
    add("shell", "open a terminal in a chat's container", "chat")
    c = add("add", "share a folder, read-only unless you say --write", "chat", "folder")
    c.add_argument("--write", action="store_true", help="let the chat change the real folder")
    c.add_argument("--name", help="the name it gets under /shared")
    c.add_argument("--yes", action="store_true", help="confirm sharing a very broad folder")
    c = add("level", "change a shared folder to read, review or write", "chat", "name")
    c.add_argument("level", choices=["read", "review", "write"])
    c.add_argument("--yes", action="store_true", help="also when changes that you haven't applied are lost")
    add("remove", "stop sharing a folder", "chat", "name").add_argument("--yes", action="store_true", help="also when changes that you haven't applied are lost")
    add("install", "install system packages in a chat's container", "chat").add_argument("packages", nargs="+")
    add("open", "open a chat's files in Explorer", "chat").add_argument("--archive", action="store_true")
    add("stop", "stop a chat's container", "chat")
    c = add("delete", "delete a chat, its container and its workspace", "chat")
    c.add_argument("--yes", action="store_true", help="don't ask")
    c.add_argument("--no-archive", action="store_true", help="delete its archive too, instead of keeping a copy")
    add("cleanup", "stop idle containers, and delete the workspaces of chats that weren't used for a long time")
    add("build", "build the images again, after changing the list of programs")
    add("check", "test that the limits really hold on this PC")
    return p


def main():
    args = parser().parse_args()
    if args.cmd == "web" and args.tray:
        desktop.attach()
    settings = Settings()
    box = Sandbox(settings)
    if args.cmd == "build":
        return build(box)
    if args.cmd in ("check", "run", "shell", "install"):
        wait_for_docker(box)
        box.images.need("base", told=lambda text: print(text, flush=True))
    if args.cmd == "check":
        from .check import check
        return check(box)
    if args.cmd == "web":
        return web(box, not args.no_open)
    if args.cmd == "tray":
        return with_icon(box, not args.quiet, args.anyway)
    if args.cmd == "new":
        print(box.create(args.title))
    elif args.cmd == "list":
        chats = [c for c in box.list() if not c["parent"]]
        if not chats:
            print("No chats yet. Make one with: qubane new \"My chat\"")
        for c in chats:
            print("%s  %-8s %s" % (c["id"], "running" if c["running"] else "expired" if c["state"] == "expired" else "stopped", c["title"]))
            for f in c["folders"]:
                print("          %-5s /shared/%s  =  %s" % (f["level"], f["name"], f["path"]))
    elif args.cmd == "cleanup":
        print("Stopped: " + (", ".join(box.stop_idle()) or "nothing"))
        print("Workspaces deleted: " + (", ".join(box.expire()) or "none"))
    else:
        cid = find(box, args.chat)
        if args.cmd == "run":
            words = args.command[1:] if args.command[:1] == ["--"] else args.command
            if not words:
                raise SandboxError("Say what to run, for example: qubane run %s \"ls -la\"" % cid)
            started(box, cid)
            result = box.run(cid, " ".join(words), on_output=lambda t: (sys.stdout.write(t), sys.stdout.flush()))
            if result["timed_out"]:
                print("\nStopped: it ran longer than %d seconds." % settings.command_timeout)
            elif result["container_stopped"]:
                print("\nThe container was stopped while this ran.")
            return result["exit_code"]
        if args.cmd == "shell":
            started(box, cid)
            with box.using(cid):
                return subprocess.run(["docker", "exec", "-it", box.container(cid), "/bin/bash"]).returncode
        if args.cmd == "add":
            level = "write" if args.write else "read"
            try:
                f = box.add_folder(cid, args.folder, level, args.name, confirmed=args.yes)
            except NeedsConfirmation as e:
                raise SandboxError("%s\nTo share it anyway, add --yes." % e)
            print("%s is now %s (%s)." % (f["path"], f["where"], "can be changed" if args.write else "read-only"))
            if f["name"] == "folder" and not args.name:
                print("Its name has no plain letters. To choose one, remove it and add it again with --name.")
            for text in f["warnings"]:
                print("Careful: " + text)
        elif args.cmd == "level":
            folder = next((f for f in box.store.folders(cid) if f["name"] == args.name), None)
            try:
                report(box.set_level(cid, args.name, args.level, args.yes))
            except NeedsConfirmation as e:
                raise SandboxError("%s\nTo do it anyway, add --yes." % e)
            print("/shared/%s is now %s." % (args.name, {"read": "read-only", "review": "writable with review: see the changes on the page", "write": "writable"}[args.level]))
            for text in box.look_at_folder(folder["path"], args.level)["warnings"]:
                print("Careful: " + text)
        elif args.cmd == "remove":
            try:
                report(box.remove_folder(cid, args.name, args.yes))
            except NeedsConfirmation as e:
                raise SandboxError("%s\nTo do it anyway, add --yes." % e)
            print("/shared/%s is no longer shared." % args.name)
        elif args.cmd == "install":
            box.install_packages(cid, args.packages)
            print("Installed.")
        elif args.cmd == "open":
            where = box.open_folder(cid, args.archive)
            from .server import open_in_windows
            print(open_in_windows(where)[1])
        elif args.cmd == "stop":
            box.stop(cid)
            print("Stopped.")
        elif args.cmd == "delete":
            title = box.chat(cid)["title"]
            what = "its archive too" if args.no_archive else "its archive is kept"
            if not args.yes and input("Delete the chat \"%s\" (%s) and its workspace, %s? [y/N] " % (title, cid, what)).strip().lower() != "y":
                print("Nothing was deleted.")
                return 0
            kept = box.delete(cid, keep_archive=not args.no_archive)
            print("Deleted." + (" Its archive is in %s" % kept if kept else ""))
    return 0


def interrupted(*_):
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    if desktop.tray:  # its input may end while this closes
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, interrupted)  # the terminal was closed
    signal.signal(signal.SIGTERM, interrupted)
    try:
        sys.exit(main())
    except BrokenPipeError:
        os._exit(141)
    except (SandboxError, ValueError, OSError, sqlite3.Error) as e:  # the last two are such as a full disk
        print("qubane: %s" % e, file=sys.stderr)
        if desktop.tray:
            desktop.tray.say(type="failed", why=str(e))
        elif sys.argv[1:3] == ["tray", "--anyway"]:  # from the menu, without a terminal
            desktop.tell("Qubane could not start", str(e), "")
        elif sys.argv[1:2] == ["web"] and os.path.exists("/usr/local/bin/qubane-update"):  # its window may be gone at once
            tell_windows("Qubane could not start.\n\n%s" % e)
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        sys.exit(130)
