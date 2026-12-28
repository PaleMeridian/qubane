"""A stand-in for PowerShell, for tests of qubane/windows.py: does what the script there does."""

import os
import socket
import sys
import threading

port = int(sys.stdin.buffer.raw.readline())
try:
    s = socket.create_connection(("127.0.0.1", port), 5)
    s.settimeout(None)
except OSError:
    os.write(1, b"-")
    sys.exit()
os.write(1, b"+")


def there():
    while data := os.read(0, 65536):
        s.sendall(data)
    os._exit(0)


threading.Thread(target=there, daemon=True).start()
while data := s.recv(65536):
    os.write(1, data)
