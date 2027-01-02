"""Reads the text of Word and Excel files, to tell the model what you changed in one. Only the standard library is used.
The files come from chats, so everything has a limit: a small file can be made to unfold into gigabytes."""

import io
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
MOST = 60 << 20       # of XML, unpacked
MOST_TEXT = 4 << 20   # what comes out
MOST_PARTS = 2000000  # elements looked at


class Out(list):
    """Lines, up to a limit."""
    size = seen = 0

    def add(self, line):
        self.size += len(line) + 1
        if self.size > MOST_TEXT:
            raise ValueError("too much text")
        self.append(line)

    def count(self, elements):
        for e in elements:
            self.seen += 1
            if self.seen > MOST_PARTS:
                raise ValueError("too large")
            yield e


def part(z, name):
    info = z.getinfo(name)
    if info.file_size > MOST:
        raise ValueError("too large")
    with z.open(info) as f:
        data = f.read(MOST + 1)
    if len(data) > MOST or b"\0" in data or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise ValueError("not an Office file")  # these can grow without end
    return ET.fromstring(data)


def docx(z):
    out = Out()
    for p in part(z, "word/document.xml").iter(W + "p"):
        for line in "".join({W + "t": e.text or "", W + "tab": "\t", W + "br": "\n", W + "cr": "\n"}.get(e.tag, "") for e in out.count(p.iter())).split("\n"):
            out.add(line)
    return "\n".join(out)


def xlsx(z):
    strings = []
    if "xl/sharedStrings.xml" in z.namelist():
        strings = ["".join(t.text or "" for t in si.iter(S + "t")) for si in part(z, "xl/sharedStrings.xml").iter(S + "si")]
    links = {r.get("Id"): r.get("Target") for r in part(z, "xl/_rels/workbook.xml.rels")}
    out = Out()
    for sheet in part(z, "xl/workbook.xml").iter(S + "sheet"):
        target = links.get(sheet.get(R + "id")) or ""
        path = target.lstrip("/") if target.startswith("/") else posixpath.normpath("xl/" + target)
        if path not in z.namelist() or "worksheets" not in path:
            continue
        for c in out.count(part(z, path).iter(S + "c")):
            f, v = c.find(S + "f"), c.find(S + "v")
            text = v.text if v is not None and v.text else ""
            if f is not None and f.text:
                text = "=" + f.text
            elif c.get("t") == "s" and text:
                text = strings[int(text)]
            elif c.get("t") == "inlineStr":
                text = "".join(t.text or "" for t in c.iter(S + "t"))
            if text:
                out.add("%s!%s: %s" % (sheet.get("name"), c.get("r"), re.sub(r"\s*\n\s*", " / ", text)))
    return "\n".join(out)


def text_of(path, data):
    """The text of a file in lines, or None when it has none that can be read."""
    end = path.rsplit(".", 1)[-1].lower()
    if end in ("docx", "docm", "xlsx", "xlsm"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                return (docx if end.startswith("doc") else xlsx)(z)
        except (zipfile.BadZipFile, ET.ParseError, KeyError, ValueError, IndexError, NotImplementedError, RuntimeError, EOFError, OSError):
            return None
    return None if b"\0" in data[:8192] else data.decode("utf-8", "replace")
