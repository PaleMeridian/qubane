"""Downloads the Camoucat browser, checks it, and unpacks it to /opt/camoucat. Runs while the browser's image is built."""

import hashlib
import os
import sys
import urllib.request
import zipfile

URL, SUM, TARGET = sys.argv[1], sys.argv[2], "/opt/camoucat"
LEFT_OUT = ("fonts/M/", "fonts/L/", "fonts/LM/")  # only a browser that says it's a Mac or a Linux PC needs these. Qubane's says Windows

done, said, digest = 0, 0, hashlib.sha256()
with urllib.request.urlopen(URL, timeout=60) as answer, open("/tmp/camoucat.zip", "wb") as f:
    size = int(answer.headers.get("Content-Length") or 0)
    while data := answer.read(1 << 20):
        f.write(data)
        digest.update(data)
        done += len(data)
        if size and done * 10 // size > said:
            said = done * 10 // size
            print("Camoucat: %d%% of %d MB" % (said * 10, size >> 20), flush=True)
if digest.hexdigest() != SUM:
    sys.exit("The download of Camoucat is damaged, or isn't the version that Qubane expects. Run qubane build again.")
with zipfile.ZipFile("/tmp/camoucat.zip") as z:
    for entry in z.infolist():
        if entry.filename.startswith(LEFT_OUT):
            continue
        path = z.extract(entry, TARGET)
        os.chmod(path, 0o755 if entry.is_dir() or entry.external_attr >> 16 & 0o100 else 0o644)
os.remove("/tmp/camoucat.zip")
