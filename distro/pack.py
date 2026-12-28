"""Leaves out of the file system what Docker put there for building, and WSL makes by itself."""

import sys
import tarfile

LEFT_OUT = {".dockerenv", "etc/resolv.conf", "etc/hosts", "etc/hostname", "etc/mtab"}
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as old, tarfile.open(fileobj=sys.stdout.buffer, mode="w|", format=tarfile.PAX_FORMAT) as new:
    for entry in old:
        if entry.name.removeprefix("./") not in LEFT_OUT:
            new.addfile(entry, old.extractfile(entry) if entry.isreg() else None)
