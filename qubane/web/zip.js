// Reads and writes zip files, which is what Word and Excel files are. What isn't changed is passed on as it was.
const utf8 = new TextEncoder(), text = new TextDecoder();
async function through(data, stream, most = Infinity) {
  const out = [], reader = new Blob([data]).stream().pipeThrough(stream).getReader();
  let size = 0, at = 0;
  for (let r; !(r = await reader.read()).done;) { out.push(r.value); if ((size += r.value.length) > most) { reader.cancel().catch(() => {}); throw new Error("This file is damaged: it holds more than it says."); } }
  const all = new Uint8Array(size);
  for (const b of out) { all.set(b, at); at += b.length; }
  return all;
}
const TABLE = Uint32Array.from({ length: 256 }, (_, n) => { for (let k = 0; k < 8; k++) n = n & 1 ? 0xedb88320 ^ (n >>> 1) : n >>> 1; return n; });
const crc32 = (data) => { let c = 0xffffffff; for (let i = 0; i < data.length; i++) c = TABLE[(c ^ data[i]) & 255] ^ (c >>> 8); return (c ^ 0xffffffff) >>> 0; };
const MOST = 200 << 20;

export class Zip {
  constructor(bytes) {
    this.parts = new Map(); // name -> {raw, method, crc, size}
    if (!bytes) return;
    const v = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength), wrong = () => { throw new Error("This isn't a Word or Excel file that can be read."); };
    let end = bytes.length - 22;
    while (end >= 0 && end > bytes.length - 66000 && v.getUint32(end, true) !== 0x06054b50) end--;
    if (end < 0 || v.getUint32(end, true) !== 0x06054b50) wrong();
    let at = v.getUint32(end + 16, true), total = 0;
    for (let n = v.getUint16(end + 10, true); n > 0; n--) {
      if (at + 46 > bytes.length || v.getUint32(at, true) !== 0x02014b50) wrong();
      const [names, extra, comment] = [28, 30, 32].map((o) => v.getUint16(at + o, true)), name = text.decode(bytes.subarray(at + 46, at + 46 + names)), start = v.getUint32(at + 42, true);
      if (v.getUint16(at + 8, true) & 1) throw new Error("This file has a password, so it can't be shown.");
      const from = start + 30 + v.getUint16(start + 26, true) + v.getUint16(start + 28, true), size = v.getUint32(at + 24, true);
      total += size;
      if (total > MOST) throw new Error("This file is too large to show.");
      if (!name.endsWith("/")) this.parts.set(name, { raw: bytes.subarray(from, from + v.getUint32(at + 20, true)), method: v.getUint16(at + 10, true), crc: v.getUint32(at + 16, true), size });
      at += 46 + names + extra + comment;
    }
  }
  has(name) { return this.parts.has(name); }
  async bytes(name) {
    const p = this.parts.get(name);
    if (!p) return null;
    if (p.method === 0) return p.raw;
    if (p.method !== 8) throw new Error("This file is packed in a way that can't be read.");
    return through(p.raw, new DecompressionStream("deflate-raw"), p.size);
  }
  async text(name) { const b = await this.bytes(name); return b && text.decode(b); }
  async xml(name) {
    const t = await this.text(name);
    if (t === null) return null;
    const doc = new DOMParser().parseFromString(t, "application/xml");
    if (doc.querySelector("parsererror")) throw new Error("A part of this file is damaged: " + name);
    return doc;
  }
  async set(name, data) {
    const bytes = typeof data === "string" ? utf8.encode(data) : data, small = bytes.length > 100 ? await through(bytes, new CompressionStream("deflate-raw")) : bytes;
    this.parts.set(name, { raw: small, method: small === bytes ? 0 : 8, crc: crc32(bytes), size: bytes.length });
  }
  delete(name) { this.parts.delete(name); }
  write() {
    const out = [], index = [];
    let at = 0;
    for (const [name, p] of this.parts) {
      const title = utf8.encode(name), head = (size, sign) => { const b = new Uint8Array(size + title.length), v = new DataView(b.buffer), o = size - 26; v.setUint32(0, sign, true); b.set(title, size); return [b, v, o]; };
      const fill = (v, o) => { v.setUint16(o, 20, true); v.setUint16(o + 2, 0x800, true); v.setUint16(o + 4, p.method, true); v.setUint32(o + 6, 0x5c210000, true); v.setUint32(o + 10, p.crc, true); v.setUint32(o + 14, p.raw.length, true); v.setUint32(o + 18, p.size, true); v.setUint16(o + 22, title.length, true); };
      const [local, lv] = head(30, 0x04034b50), [entry, ev] = head(46, 0x02014b50);
      fill(lv, 4); fill(ev, 6);
      ev.setUint16(4, 20, true); ev.setUint32(42, at, true);
      out.push(local, p.raw); index.push(entry);
      at += local.length + p.raw.length;
    }
    const size = index.reduce((n, e) => n + e.length, 0), end = new Uint8Array(22), v = new DataView(end.buffer);
    v.setUint32(0, 0x06054b50, true); v.setUint16(8, index.length, true); v.setUint16(10, index.length, true); v.setUint32(12, size, true); v.setUint32(16, at, true);
    const all = new Uint8Array(at + size + 22);
    let to = 0;
    for (const b of [...out, ...index, end]) { all.set(b, to); to += b.length; }
    return all;
  }
}
