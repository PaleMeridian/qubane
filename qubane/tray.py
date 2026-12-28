"""The icon in the panel of a Linux desktop, with the same menu as tray.ps1 on Windows. Qubane itself runs beside it, as a program
that this one started. See desktop.py for how they talk."""

import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time

from . import desktop, windows

PACKAGES = """The icon needs two more packages. On Debian and Ubuntu:

    sudo apt install python3-gi gir1.2-ayatanaappindicator3-0.1

On Fedora they are called python3-gobject and libayatana-appindicator-gtk3, on Arch python-gobject and libayatana-appindicator.
Without the icon, use: qubane web"""
CLOSING = 60  # seconds that Qubane gets to stop its chats


class NoIcon(Exception):
    pass


def load():
    if windows.here():
        raise NoIcon("Linux in WSL has no panel for an icon. Use: qubane web")
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        for name in ("AyatanaAppIndicator3", "AppIndicator3"):
            with contextlib.suppress(ValueError):
                gi.require_version(name, "0.1")
                break
        else:
            raise NoIcon(PACKAGES)
        from gi.repository import Gio, GLib, Gtk
        indicator = getattr(__import__("gi.repository", fromlist=[name]), name)
    except (ImportError, ValueError):
        raise NoIcon(PACKAGES)
    if not Gtk.init_check([])[0]:
        raise NoIcon("There is no desktop here to show the icon on. Use: qubane web")
    return Gtk, GLib, Gio, indicator


def held(path):
    """Does another program hold this lock?"""
    with open(path, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def run(settings, show):
    from .server import web_key
    parts, locks = load(), os.path.join(settings.data, "locks")
    lock = open(os.path.join(locks, "tray"), "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:  # its icon is there already
        if show and held(os.path.join(locks, "web")):
            open_page("http://localhost:%d/#key=%s" % (settings.web_port, web_key(settings.data)))
        elif show:
            lock.seek(0)
            os.kill(int(lock.read()), signal.SIGUSR1)
        return 0
    lock.truncate(0)
    lock.write("%d\n" % os.getpid())
    lock.flush()
    Icon(parts, show).run()
    return 0


def open_page(address):
    from .server import open_in_windows
    open_in_windows(address, page=True)


class Icon:
    def __init__(self, parts, show):
        self.gtk, self.glib, gio, indicator = parts
        self.show, self.child, self.address, self.why, self.closing = show, None, "", "", 0
        self.menu, self.starts = self.gtk.Menu(), None
        self.first = self._line("Open Qubane", self.open)
        if desktop.can_start():
            self.starts = self.gtk.CheckMenuItem(label="Start when you log in", active=desktop.autostart())
            self.starts.connect("toggled", self.set_start)
            self.menu.append(self.starts)
            self.watch = gio.File.new_for_path(desktop.autostart_file()).monitor_file(gio.FileMonitorFlags.NONE, None)  # the page can change it too
            self.watch.connect("changed", lambda *_: self.starts.set_active(desktop.autostart()))
        self.last = self._line("Quit", self.quit)
        self.menu.show_all()
        self.icon = indicator.Indicator.new("qubane", desktop.ICON + ".svg", indicator.IndicatorCategory.APPLICATION_STATUS)
        self.icon.set_title("Qubane")
        self.icon.set_menu(self.menu)
        self.icon.set_secondary_activate_target(self.first)  # a click with the middle button
        self.icon.set_status(indicator.IndicatorStatus.ACTIVE)

    def _line(self, text, work):
        item = self.gtk.MenuItem(label=text)
        item.connect("activate", lambda _: work())
        self.menu.append(item)
        return item

    def run(self):
        for number, work in ((signal.SIGTERM, self.quit), (signal.SIGHUP, self.quit), (signal.SIGINT, self.quit), (signal.SIGUSR1, self.open)):
            self.glib.unix_signal_add(self.glib.PRIORITY_DEFAULT, number, lambda work=work: work() or True)
        self.glib.timeout_add_seconds(5, self.look)
        self.start()
        self.gtk.main()

    def look(self):
        if not self.icon.get_property("connected"):
            print("This desktop doesn't show the icon. GNOME needs the extension AppIndicator for it.", file=sys.stderr)

    # -- Qubane itself

    def start(self):
        self.address, self.why, self.closing = "", "", 0
        self.first.set_label("Open Qubane")
        self.child = subprocess.Popen([sys.executable, "-P", "-m", "qubane", "web", "--tray"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)  # so that Ctrl+C only ends this one, which then ends that one
        threading.Thread(target=self.listen, args=(self.child,), daemon=True).start()

    def listen(self, child):
        for line in child.stdout:
            with contextlib.suppress(ValueError):
                self.glib.idle_add(self.heard, json.loads(line))
        child.wait()
        self.glib.idle_add(self.ended, child)

    def heard(self, what):
        if what["type"] == "ready":
            self.address = what["address"]
            if self.show:
                self.open()
        elif what["type"] == "elsewhere":  # it runs in a terminal, so there is nothing to do here
            if self.show:
                open_page(what["address"])
            self.show, self.closing = False, time.monotonic()
        elif what["type"] == "failed":
            self.why = what["why"]

    def ended(self, child):
        started, self.address, self.child = self.address, "", None
        if self.closing and not self.show:
            return self.gtk.main_quit()
        if self.closing:  # it was opened again while it was closing
            return self.start()
        self.first.set_label("Start Qubane")
        title, why = "Qubane ended by itself" if started else "Qubane could not start", self.why or "It gave no reason (code %d)." % child.returncode
        if self.show:
            self.show = False
            box = self.gtk.MessageDialog(message_type=self.gtk.MessageType.WARNING, buttons=self.gtk.ButtonsType.CLOSE, text=title, secondary_text=why)
            box.connect("response", lambda *_: box.destroy())
            box.show()
        else:
            desktop.tell(title, why, "")

    # -- the menu

    def open(self):
        if self.address and not self.closing:
            open_page(self.address)
            self.show = False
            return
        self.show = True  # when it's ready
        if not self.child:
            self.start()

    def set_start(self, item):
        if item.get_active() != desktop.autostart():
            desktop.autostart(item.get_active())

    def quit(self):
        self.show = False
        if not self.child:
            return self.gtk.main_quit()
        if not self.closing:
            self.closing = time.monotonic()
            with contextlib.suppress(OSError):
                self.child.stdin.write(b"quit\n")
                self.child.stdin.close()
            self.glib.timeout_add_seconds(CLOSING, self.child.kill)
