"""Programs on Windows that only listen there, such as Ollama, LM Studio or your own server at 127.0.0.1. In WSL, that address
is Linux itself, and Windows doesn't let anything in from outside. So a small PowerShell script connects to it from within
Windows, and passes on what is said."""

import base64
import contextlib
import http.client
import logging
import os
import select
import socket
import subprocess
import threading

log = logging.getLogger("qubane")
NEAR = ("localhost", "127.0.0.1", "::1")
PROGRAMS = (["powershell.exe"], ["/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"])
IDLE = 600  # seconds that one waits for the next connection. Starting it takes a moment
# It gets the port as its first line, answers + or -, and is only a pipe after that.
SCRIPT = """
$in = [Console]::OpenStandardInput(); $out = [Console]::OpenStandardOutput(); $line = ''
while (($c = $in.ReadByte()) -ge 0 -and $c -ne 10) { $line += [char]$c }
if ($line -eq '') { exit }
$to = $null
foreach ($ip in '127.0.0.1', '::1') {
  $try = New-Object Net.Sockets.TcpClient ([Net.IPAddress]::Parse($ip).AddressFamily)
  try { $try.Connect($ip, [int]$line); $to = $try; break } catch { $try.Close() }
}
if (-not $to) { $out.WriteByte(45); $out.Flush(); exit }
$to.NoDelay = $true; $s = $to.GetStream(); $out.WriteByte(43); $out.Flush()
$both = [Threading.Tasks.Task[]]@($in.CopyToAsync($s), $s.CopyToAsync($out))
[void][Threading.Tasks.Task]::WaitAny($both); $out.Flush(); [Environment]::Exit(0)
"""
lock, spare, later = threading.Lock(), None, None


def here():
    """Is there a Windows around this Linux?"""
    return "microsoft" in os.uname().release.lower()


def start():
    for program in PROGRAMS:
        with contextlib.suppress(OSError):
            p = subprocess.Popen([*program, "-NoProfile", "-NonInteractive", "-InputFormat", "None", "-EncodedCommand", base64.b64encode(SCRIPT.encode("utf-16-le")).decode()],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True, bufsize=0)
            threading.Thread(target=p.wait, daemon=True).start()
            return p
    return None


def end(p):
    for pipe in (p.stdin, p.stdout):
        with contextlib.suppress(OSError):
            pipe.close()
    with contextlib.suppress(OSError):
        p.kill()


def take():
    """One that has started already, or a new one. Another one starts for the next time."""
    global spare
    with lock:
        p, spare = spare, None
        if later:
            later.cancel()
    p = p if p and p.poll() is None else start()

    def renew():
        global spare, later

        def tidy():
            global spare
            with lock:
                if spare is not mine:
                    return
                spare = None
            if mine:
                end(mine)
        with lock:
            if spare and spare.poll() is None:
                return
            mine = spare = start()
            later = threading.Timer(IDLE, tidy)  # at once, so that whoever takes the spare one also ends this
            later.daemon = True
            later.start()
    threading.Thread(target=renew, daemon=True).start()
    return p


def connect(port, timeout=20):
    """A socket that leads to this port on Windows, or None when nothing answers there."""
    p = take()
    if not p:
        return None
    try:
        p.stdin.write(b"%d\n" % port)
        ready = select.select([p.stdout], [], [], timeout)[0]
        if not ready or os.read(p.stdout.fileno(), 1) != b"+":
            end(p)
            return None
    except (OSError, ValueError):
        end(p)
        return None
    ours, theirs = socket.socketpair()

    def there():
        with contextlib.suppress(OSError, ValueError):
            to = p.stdin.fileno()
            os.set_blocking(to, False)
            watch = select.poll()
            watch.register(theirs, select.POLLRDHUP)
            watch.register(to, select.POLLOUT)
            while data := theirs.recv(65536):
                while data:
                    if any(fd != to for fd, _ in watch.poll()):  # the request was given up while Windows didn't take more of it
                        return end(p)
                    with contextlib.suppress(BlockingIOError):
                        data = data[os.write(to, data):]
        end(p)

    def back():
        with contextlib.suppress(OSError, ValueError):
            while data := os.read(p.stdout.fileno(), 65536):
                theirs.sendall(data)
        with contextlib.suppress(OSError):
            theirs.shutdown(socket.SHUT_RDWR)
    for work in (there, back):
        threading.Thread(target=work, daemon=True).start()
    return ours


class Connection(http.client.HTTPConnection):
    """HTTP that also finds what listens on Windows' own localhost."""

    def connect(self):
        try:
            super().connect()
        except ConnectionRefusedError:
            if self.host not in NEAR or not here():
                raise
            self.sock = connect(self.port)
            if not self.sock:
                raise ConnectionRefusedError("refused, also on Windows")
            self.sock.settimeout(self.timeout)
