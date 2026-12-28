"""agy starts this as its MCP server. It only passes on what is said between agy and Qubane, which has the tools."""

import os
import socket
import sys
import threading

s = socket.socket(socket.AF_UNIX)
s.connect("/data/tools")
s.sendall(sys.argv[1].encode() + b"\n")


def there():
    while data := os.read(0, 65536):
        s.sendall(data)
    s.shutdown(socket.SHUT_WR)


threading.Thread(target=there, daemon=True).start()
while data := s.recv(65536):
    os.write(1, data)
