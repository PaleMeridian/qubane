// Shows an Excel workbook, and lets you change its cells. Only the cells you change are written, everything else in the
// file stays as it is: styles, charts, filters, macros.
import { el } from "/md.js";
import { say } from "/ui.js";
import { Zip } from "/zip.js";
import { common } from "/doc.js";
import { budget, builtIn, cellAt, cellName, complete, dateOf, era, evaluate, forFile, format, formatText, forYou, isDate, letters, moved, Need, parse, refsOf, serialOf, str, Unknown, Wrong } from "/formula.js";

const MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main", REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships";
const kids = (node, name) => [...(node?.children || [])].filter((n) => n.localName === name), kid = (node, name) => { for (const n of node?.children || []) if (n.localName === name) return n; return null; };
const yes = (v) => v === "1" || v === "true"; // LibreOffice writes true, Excel 1
const readable = (t) => t.replace(/_x([0-9A-Fa-f]{4})_/g, (_, c) => String.fromCharCode(parseInt(c, 16))).replace(/\r\n?/g, "\n"), storable = (t) => t.replace(/_x(?=[0-9A-Fa-f]{4}_)/g, "_x005F_x");
const words = (node) => readable([...node.getElementsByTagNameNS("*", "t")].filter((t) => t.parentNode.localName !== "rPh").map((t) => t.textContent).join("")); // without the reading aids for Japanese
const MOST_ROWS = 100000, MOST_COLUMNS = 256;
const key = (r, c) => r * 16384 + c;

// ---------------------------------------------------------------- the workbook

class Sheet {
  constructor(book, index, name, path, source, hidden) { Object.assign(this, { book, index, name, path, source, hidden, touched: false }); }
  load() {
    this.xml = new DOMParser().parseFromString(this.source, "application/xml");
    if (this.xml.querySelector("parsererror")) throw new Error("The sheet " + this.name + " is damaged.");
    this.source = null;
    const root = this.xml.documentElement;
    this.data = kid(root, "sheetData");
    if (!this.data) throw new Error("The sheet " + this.name + " is damaged.");
    this.cells = new Map(); this.rows = new Map(); this.formulas = new Set(); this.shared = new Map(); this.arrays = [];
    this.lastRow = this.lastColumn = -1;
    let r = -1;
    for (const row of kids(this.data, "row")) {
      r = row.hasAttribute("r") ? Number(row.getAttribute("r")) - 1 : r + 1;
      row.setAttribute("r", r + 1); // some files leave the places out. With them, nothing moves when a cell goes
      this.rows.set(r, row);
      let c = -1;
      for (const node of row.children) {
        if (node.localName !== "c") continue;
        const at = node.hasAttribute("r") && cellAt(node.getAttribute("r"));
        c = at ? at[1] : c + 1;
        if (!at) node.setAttribute("r", cellName(r, c));
        this.read(r, c, node);
      }
    }
    this.columns = kids(kid(root, "cols"), "col").map((n) => ({ from: n.getAttribute("min") - 1, to: n.getAttribute("max") - 1, width: Number(n.getAttribute("width")), hidden: yes(n.getAttribute("hidden")) }));
    this.width = Number(kid(root, "sheetFormatPr")?.getAttribute("defaultColWidth")) || 9.6;
    this.height = Number(kid(root, "sheetFormatPr")?.getAttribute("defaultRowHeight")) || 15;
    this.merges = kids(kid(root, "mergeCells"), "mergeCell").map((m) => m.getAttribute("ref").split(":").map(cellAt)).filter((m) => m[0] && m[1]).map(([a, b]) => ({ r1: a[0], c1: a[1], r2: b[0], c2: b[1] }));
    const pane = this.xml.getElementsByTagNameNS("*", "pane")[0];
    this.frozen = pane?.getAttribute("state")?.startsWith("frozen") ? Math.min(20, Number(pane.getAttribute("ySplit")) || 0) : 0;
    this.pictures = !!kid(root, "drawing");
    return this;
  }
  read(r, c, node) { // what a cell in the file says
    const cell = { r, c, node, style: Number(node.getAttribute("s")) || 0 }, type = node.getAttribute("t") || "n", f = kid(node, "f"), v = kid(node, "v")?.textContent;
    if (type === "inlineStr") cell.value = words(node);
    else if (v === undefined || (v === "" && type !== "str")) cell.value = null;
    else cell.value = type === "s" ? this.book.strings[Number(v)] ?? "" : type === "str" ? readable(v) : type === "b" ? v === "1" || v === "true" : type === "e" ? new Wrong(v) : type === "d" ? serialOf(...v.slice(0, 10).split("-").map(Number)) : Number(v);
    if (f) {
      const si = f.getAttribute("t") === "shared" && f.getAttribute("si");
      if (si && f.textContent) this.shared.set(si, { r, c, text: f.textContent });
      const first = si && this.shared.get(si);
      cell.formula = f.textContent || (first ? moved(first.text, r - first.r, c - first.c) : null);
      cell.array = ["array", "dataTable"].includes(f.getAttribute("t"));
      const [from, to] = cell.array ? (f.getAttribute("ref") || cellName(r, c)).split(":").map(cellAt) : [];
      if (from && to && (to[0] > from[0] || to[1] > from[1])) this.arrays.push({ r1: from[0], c1: from[1], r2: to[0], c2: to[1], of: cell });
      if (cell.formula || cell.array) { cell.formula ||= ""; cell.cached = !!v || type === "str" && v !== undefined; this.formulas.add(cell); }
    }
    this.cells.set(key(r, c), cell);
    if (cell.value !== null || cell.formula || cell.style) { if (r > this.lastRow) this.lastRow = r; if (c > this.lastColumn && (cell.value !== null || cell.formula)) this.lastColumn = c; }
    return cell;
  }
  at(r, c) { return this.cells.get(key(r, c)); }
  array(r, c) { return this.arrays.find((a) => r >= a.r1 && r <= a.r2 && c >= a.c1 && c <= a.c2); }
}

export class Book {
  static async open(bytes) {
    const b = new Book();
    b.zip = new Zip(bytes);
    const main = await b.zip.xml("xl/workbook.xml"), rels = await b.zip.xml("xl/_rels/workbook.xml.rels");
    if (!main || !rels) throw new Error("This isn't an Excel file that can be read.");
    b.main = main;
    b.shift = yes(kid(main.documentElement, "workbookPr")?.getAttribute("date1904")) ? 1462 : 0; // days counted from 1904, as old Excels on a Mac did
    const targets = new Map(kids(rels.documentElement, "Relationship").map((r) => [r.getAttribute("Id"), r.getAttribute("Target").replace(/^\/?(xl\/)?/, "xl/")]));
    b.strings = kids((await b.zip.xml("xl/sharedStrings.xml"))?.documentElement, "si").map(words);
    await b.readStyles();
    b.sheets = [];
    for (const [place, s] of kids(kid(main.documentElement, "sheets"), "sheet").entries()) {
      const path = targets.get(s.getAttributeNS(REL, "id")), source = path?.includes("worksheets/") && await b.zip.text(path);
      if (source) { const made = new Sheet(b, b.sheets.length, s.getAttribute("name"), path, source, (s.getAttribute("state") || "visible") !== "visible"); made.place = place; b.sheets.push(made); }
    }
    if (!b.sheets.length) throw new Error("There are no sheets in this file.");
    b.names = new Map(kids(kid(main.documentElement, "definedNames"), "definedName").map((n) => [(n.hasAttribute("localSheetId") ? n.getAttribute("localSheetId") + "!" : "") + n.getAttribute("name").toLowerCase(), n.textContent]));
    for (const s of b.sheets) { s.load(); await b.readTables(s); }
    b.settle((c) => !c.cached);
    return b;
  }
  async readTables(s) {
    s.tables = [];
    for (const r of kids((await this.zip.xml(s.path.replace(/([^/]+)$/, "_rels/$1.rels")))?.documentElement, "Relationship").filter((r) => r.getAttribute("Type").endsWith("/table"))) {
      const path = "xl/" + r.getAttribute("Target").replace(/^(\.\.\/|\/xl\/)/, ""), xml = await this.zip.xml(path), t = xml?.documentElement, [a, b] = (t?.getAttribute("ref") || "").split(":").map((x) => cellAt(x));
      if (a && b) s.tables.push({ sheet: s, path, xml, name: (t.getAttribute("displayName") || t.getAttribute("name")).toLowerCase(), r1: a[0], c1: a[1], r2: b[0], c2: b[1], head: t.getAttribute("headerRowCount") === "0" ? 0 : 1, foot: Number(t.getAttribute("totalsRowCount")) || 0, columns: kids(kid(t, "tableColumns"), "tableColumn") });
    }
  }

  async readStyles() {
    this.styles = await this.zip.xml("xl/styles.xml");
    const root = this.styles?.documentElement, theme = await this.zip.xml("xl/theme/theme1.xml");
    const scheme = theme ? [...(theme.getElementsByTagNameNS("*", "clrScheme")[0]?.children || [])].map((n) => n.firstElementChild?.getAttribute("lastClr") || n.firstElementChild?.getAttribute("val")) : [];
    [scheme[0], scheme[1], scheme[2], scheme[3]] = [scheme[1], scheme[0], scheme[3], scheme[2]]; // Excel counts them in another order
    const color = (n) => {
      if (!n) return null;
      const rgb = n.getAttribute("rgb")?.slice(-6) || scheme[Number(n.getAttribute("theme") ?? NaN)] || { 2: "FF0000", 8: "000000", 9: "FFFFFF", 10: "FF0000", 11: "00FF00", 12: "0000FF", 13: "FFFF00" }[n.getAttribute("indexed")];
      if (!/^[0-9a-f]{6}$/i.test(rgb || "")) return null;
      const tint = Number(n.getAttribute("tint")) || 0;
      return "rgb(" + [0, 2, 4].map((i) => { const v = parseInt(rgb.slice(i, i + 2), 16); return Math.round(tint < 0 ? v * (1 + tint) : v + (255 - v) * tint); }).join(" ") + ")";
    };
    const formats = new Map(kids(kid(root, "numFmts"), "numFmt").map((n) => [Number(n.getAttribute("numFmtId")), n.getAttribute("formatCode")]));
    const on = (n, name) => { const k = kid(n, name); return !!k && !["0", "false", "none"].includes(k.getAttribute("val")); };
    const fonts = kids(kid(root, "fonts"), "font").map((n) => ({ bold: on(n, "b"), italic: on(n, "i"), under: on(n, "u"), strike: on(n, "strike"), color: color(kid(n, "color")), size: Number(kid(n, "sz")?.getAttribute("val")) || 11 }));
    const fills = kids(kid(root, "fills"), "fill").map((n) => { const p = kid(n, "patternFill"); return p && p.getAttribute("patternType") !== "none" && p.getAttribute("patternType") !== "gray125" ? color(kid(p, "fgColor")) : null; });
    this.xfs = kids(kid(root, "cellXfs"), "xf").map((n) => { const a = kid(n, "alignment"), id = Number(n.getAttribute("numFmtId")) || 0; return { ...(fonts[n.getAttribute("fontId")] || {}), fill: fills[n.getAttribute("fillId")] || null, code: formats.get(id) ?? builtIn(id) ?? "General", side: a?.getAttribute("horizontal"), up: a?.getAttribute("vertical"), wrap: yes(a?.getAttribute("wrapText")), indent: Number(a?.getAttribute("indent")) || 0 }; });
    this.base = fonts[0]?.size || 11;
  }
  style(cell) { return this.xfs[cell?.style || 0] || {}; }
  withFormat(style, id) { // the same style with another number format, for a date or a percentage you type
    const list = kid(this.styles?.documentElement, "cellXfs"), old = kids(list, "xf")[style];
    if (!old) return style;
    const n = old.cloneNode(true), look = (x) => { const c = x.cloneNode(true); c.removeAttribute("applyNumberFormat"); return new XMLSerializer().serializeToString(c); };
    n.setAttribute("numFmtId", id); n.setAttribute("applyNumberFormat", "1");
    const have = kids(list, "xf").findIndex((x) => look(x) === look(n));
    if (have >= 0) return have;
    list.append(n);
    list.setAttribute("count", kids(list, "xf").length);
    this.xfs.push({ ...this.xfs[style], code: builtIn(id) });
    this.styled = true;
    return this.xfs.length - 1;
  }

  // -- formulas

  // The tree of a name, or of a part of a table such as Costs[Price].
  naming(sheet) {
    return (name, here) => {
      if (name.includes("[")) return this.partOf(name, sheet, here);
      const text = this.names.get(sheet.place + "!" + name.toLowerCase()) ?? this.names.get(name.toLowerCase());
      if (text !== undefined) return this.tryParse(text);
      return this.partOf(name + "[]", sheet, here);
    };
  }
  tryParse(text) { try { return parse(text); } catch (e) { if (e instanceof Unknown) return { call: "?", args: [{ value: 0 }] }; throw e; } }
  partOf(name, sheet, here) {
    const [, table, inner] = name.match(/^([^[]*)\[(.*)\]$/), t = this.sheets.flatMap((s) => s.tables || []).find((t) => t.name === table.toLowerCase()), unknown = { call: "?", args: [{ value: 0 }] };
    if (!t) return name.endsWith("[]") ? null : unknown;
    let row = false, part = inner;
    if (part[0] === "@") { row = true; part = part.slice(1).replace(/^\[|\]$/g, ""); }
    else if (/^\[#This Row\],\s*\[/i.test(part)) { row = true; part = part.replace(/^\[#This Row\],\s*\[|\]$/gi, ""); }
    else if (part === "#All") return { sheet: t.sheet.name, r1: t.r1, r2: t.r2, c1: t.c1, c2: t.c2 };
    if (/[[\]#]/.test(part.replace(/'./g, "")) || row && (!here || here[0] < t.r1 + t.head || here[0] > t.r2 - t.foot)) return unknown;
    part = readable(part.replace(/'(.)/g, "$1"));
    const c = part ? t.columns.findIndex((n) => readable(n.getAttribute("name")).toLowerCase() === part.toLowerCase()) : -1;
    if (part && c < 0) return unknown;
    return { sheet: t.sheet.name, r1: row ? here[0] : t.r1 + t.head, r2: row ? here[0] : t.r2 - t.foot, c1: part ? t.c1 + c : t.c1, c2: part ? t.c1 + c : t.c2, ...(row && part ? { single: true } : {}) };
  }
  tree(cell) { if (cell.tree === undefined) { try { cell.tree = parse(cell.formula); } catch (e) { if (!(e instanceof Unknown)) throw e; cell.tree = null; } } return cell.tree; }
  find(name, here) { return name === null || name === undefined ? here : this.sheets.find((s) => s.name.toLowerCase() === name.toLowerCase()); }
  work(sheet, cell) { // work out one formula, and first what it needs. Not by calling itself: chains can be thousands long
    const stack = [[sheet, cell]];
    while (stack.length) {
      const [s, c] = stack[stack.length - 1];
      if (!c.due) { stack.pop(); c.busy = false; continue; }
      c.busy = true;
      this.shaky = false;
      let value;
      try {
        const tree = this.tree(c);
        if (!tree || c.array && s.arrays.some((a) => a.of === c)) throw new Unknown();
        value = evaluate(tree, this.reader(s, c), this.naming(s), [c.r, c.c], !!c.array);
        if (this.shaky) throw new Unknown(); // it goes by one that isn't known
        c.value = value;
        c.unsure = false;
      } catch (e) {
        if (e instanceof Need) {
          if (e.cells.some(([, d]) => d.busy)) { c.value = new Wrong("#REF!"); c.unsure = false; c.due = false; } // a circle
          else stack.push(...e.cells);
          continue;
        }
        if (!(e instanceof Unknown)) console.error(e);
        c.unsure = true; // what Excel had last stays, marked
      }
      c.due = false;
    }
  }
  reader(here) {
    const get = (ref) => {
      const s = this.find(ref.sheet, here);
      if (!s) throw new Wrong("#REF!");
      if (ref.single) {
        const c = s.at(ref.r1, ref.c1);
        if (c?.due) throw new Need([[s, c]]);
        if (c?.unsure || !c?.formula && s.arrays.length && s.array(ref.r1, ref.c1)?.of.unsure) this.shaky = true;
        return c ? c.value : null;
      }
      const r2 = Math.min(ref.r2, Math.max(ref.r1, s.lastRow)), c2 = Math.min(ref.c2, ref.open ? Math.max(ref.c1, s.lastColumn) : ref.c2), out = [], need = [];
      if ((r2 - ref.r1 + 1) * (c2 - ref.c1 + 1) > 2e6) throw new Unknown("a range this large");
      for (let r = ref.r1; r <= r2; r++) { const row = []; for (let c = ref.c1; c <= c2; c++) { const x = s.at(r, c); if (x?.due) { need.push([s, x]); if (need.length > 5000) throw new Need(need); } if (x?.unsure) this.shaky = true; row.push(x?.value ?? null); } out.push(row); }
      if (need.length) throw new Need(need);
      if (s.arrays.some((a) => a.of.unsure && a.r1 <= r2 && a.r2 >= ref.r1 && a.c1 <= c2 && a.c2 >= ref.c1)) this.shaky = true;
      out.full = [ref.r2 - ref.r1 + 1, ref.c2 - ref.c1 + 1];
      return out;
    };
    get.plain = (ref) => { // for SUBTOTAL, which leaves out hidden rows and other subtotals
      const s = this.find(ref.sheet, here);
      if (!s) return false;
      for (let r = ref.r1; r <= Math.min(ref.r2, s.lastRow); r++) { if (yes(s.rows.get(r)?.getAttribute("hidden"))) return false; for (let c = ref.c1; c <= Math.min(ref.c2, s.lastColumn); c++) if (/SUBTOTAL|AGGREGATE/i.test(s.at(r, c)?.formula || "")) return false; }
      return true;
    };
    return get;
  }
  settle(first) { // work out these, and everything that depends on them
    era(!!this.shift);
    const single = new Map(), ranges = [], blind = [], all = [];
    for (const s of this.sheets) for (const c of s.formulas) {
      all.push([s, c]);
      if (first(c)) c.due = true;
      c.refs ??= this.tree(c) ? refsOf(this.tree(c), (n) => this.naming(s)(n, [c.r, c.c])) : null;
      if (!c.refs || /\b(INDIRECT|OFFSET)\(/i.test(c.formula)) { blind.push([s, c]); continue; } // nobody knows what it looks at
      for (const ref of c.refs) {
        const t = this.find(ref.sheet, s);
        if (!t) continue;
        if (ref.single) { const k = t.index + ":" + key(ref.r1, ref.c1); if (!single.has(k)) single.set(k, []); single.get(k).push([s, c]); }
        else ranges.push([t, ref, s, c]);
      }
    }
    const fresh = this.fresh || [], queue = [...all.filter(([, c]) => c.due), ...fresh];
    if (fresh.length) for (const [, c] of blind) if (!c.due) { c.due = true; queue.push([null, c]); }
    this.fresh = [];
    const push = (s, c) => { if (!c.due) { c.due = true; queue.push([s, c]); } };
    let looked = 0;
    for (let i = 0; i < queue.length; i++) {
      const [s, c] = queue[i];
      if (!s) continue;
      for (const [t, d] of single.get(s.index + ":" + key(c.r, c.c)) || []) push(t, d);
      const a = s.arrays.find((x) => x.of === c);
      if ((looked += ranges.length) > 3e7) { for (const [, , t, d] of ranges) push(t, d); continue; } // too many to look at one by one
      for (const [t, ref, o, d] of ranges) if (!d.due && t === s && (a ? a.r1 <= ref.r2 && a.r2 >= ref.r1 && a.c1 <= ref.c2 && a.c2 >= ref.c1 : c.r >= ref.r1 && c.r <= ref.r2 && c.c >= ref.c1 && c.c <= ref.c2)) push(o, d);
      if (a) for (let r = a.r1; r <= Math.min(a.r2, s.lastRow); r++) for (let k = a.c1; k <= Math.min(a.c2, s.lastColumn); k++) for (const [t, d] of single.get(s.index + ":" + key(r, k)) || []) push(t, d);
    }
    const due = all.filter(([, c]) => c.due);
    budget(4000);
    for (const [s, c] of due) { this.work(s, c); c.worked = true; }
    return due;
  }

  // -- changing

  text(cell) { // as you'd type it, and exact
    if (!cell) return "";
    if (cell.formula) return "=" + forYou(cell.formula);
    const v = cell.value, code = this.style(cell).code || "";
    if (v === null || v === undefined) return "";
    if (typeof v !== "number") return typeof v === "string" ? (code !== "@" && (typeof typed(v) !== "string" || /^[=']/.test(v)) ? "'" + v : v) : v instanceof Wrong ? v.name : str(v);
    const exact = +v.toPrecision(15) === v ? String(+v.toPrecision(15)) : String(v);
    if (isDate(code) && v + this.shift >= 0) {
      const at = dateOf(v + this.shift).toISOString(), seconds = at.slice(17, 19) !== "00", clock = at.slice(11, seconds ? 19 : 16), t = v < 1 && !this.shift ? clock : v % 1 ? at.slice(0, 10) + " " + clock : at.slice(0, 10), back = typed(t);
      if (Math.abs((back?.date !== undefined ? back.date - this.shift : back?.time) - v) < 1e-8) return t;
      return exact;
    }
    const share = code.includes("%") && +(v * 100).toPrecision(15) + "%";
    return share && typed(share)?.share === v ? share : exact;
  }
  check(sheet, r, c, input) { // why this can't be put there, or null
    const cell = sheet.at(r, c), code = this.style(cell).code, t = input.trim();
    if (cell?.array || sheet.array(r, c)) return "This cell is part of an array formula, which can only be changed in Excel.";
    if (code !== "@" && t[0] === "=" && t.length > 1 && !complete(t.slice(1))) return "This formula isn't complete.";
    const table = sheet.tables.find((x) => x.head && x.r1 === r && c >= x.c1 && c <= x.c2);
    if (table) {
      const column = table.columns[c - table.c1], old = readable(column?.getAttribute("name") || ""), name = t.replace(/^'/, "");
      if (!name || t[0] === "=" || table.columns.some((x) => x !== column && readable(x.getAttribute("name")).toLowerCase() === name.toLowerCase())) return "A table needs a heading of its own for every column.";
      if (this.sheets.some((s) => [...s.formulas].some((f) => f.formula.toLowerCase().includes("[" + old.toLowerCase())))) return "Formulas use this heading, so it can only be changed in Excel.";
    }
    return null;
  }
  set(sheet, r, c, input, look) { // returns what undoes it. look: another style for it
    const wrong = this.check(sheet, r, c, input);
    if (wrong) throw new Error(wrong);
    const old = sheet.at(r, c), f = old && kid(old.node, "f"), si = f?.getAttribute("t") === "shared" && f.getAttribute("si");
    if (si && f.textContent) for (const other of sheet.formulas) { // the others that go by this formula get their own
      const g = kid(other.node, "f");
      if (other !== old && g?.getAttribute("si") === si) { g.textContent = other.formula; for (const n of ["t", "si", "ref"]) g.removeAttribute(n); }
    }
    const before = old?.node.cloneNode(true) || null;
    let style = look ?? (old?.style || Number(sheet.rows.get(r)?.getAttribute("s")) || 0);
    const code = this.xfs[style]?.code || "";
    let value = code === "@" ? input || null : typed(input);
    if (value?.date !== undefined) { if (!isDate(code)) style = this.withFormat(style, value.date % 1 ? 22 : 14); value = value.date - this.shift; }
    else if (value?.time !== undefined) { if (!isDate(code)) style = this.withFormat(style, 21); value = value.time; }
    else if (value?.share !== undefined) { if (!code.includes("%")) style = this.withFormat(style, Number.isInteger(+(value.share * 100).toPrecision(12)) ? 9 : 10); value = value.share; }
    const node = value === null && !style ? null : this.xmlCell(sheet, r, c);
    if (node) {
      node.replaceChildren();
      for (const n of ["t", "cm", "vm", "s"]) node.removeAttribute(n);
      if (style) node.setAttribute("s", style);
      const put = (name, t) => { const n = sheet.xml.createElementNS(MAIN, name); n.textContent = t; return n; };
      if (value?.formula) node.append(put("f", forFile(value.formula)));
      else if (typeof value === "string") { node.setAttribute("t", "inlineStr"); const is = put("is", ""), t = put("t", storable(value)); if (/^\s|\s$|\n/.test(value)) t.setAttribute("xml:space", "preserve"); is.append(t); node.append(is); }
      else if (value !== null) { if (typeof value === "boolean") node.setAttribute("t", "b"); node.append(put("v", typeof value === "boolean" ? Number(value) : value)); }
    }
    return this.place(sheet, r, c, node, before);
  }
  place(sheet, r, c, node, before) { // the cell is now this one
    const old = sheet.at(r, c);
    if (old) { sheet.formulas.delete(old); sheet.cells.delete(key(r, c)); if (old.node !== node) node ? old.node.replaceWith(node) : old.node.remove(); }
    else if (node && !node.parentNode) this.xmlCell(sheet, r, c).replaceWith(node);
    const cell = node ? sheet.read(r, c, node) : { r, c, value: null };
    sheet.touched = true;
    const table = sheet.tables.find((x) => x.head && x.r1 === r && c >= x.c1 && c <= x.c2);
    if (table && typeof cell.value !== "object") { table.columns[c - table.c1]?.setAttribute("name", storable(String(cell.value ?? "")).replace(/\n/g, "_x000a_")); table.touched = true; }
    (this.fresh ||= []).push([sheet, cell]);
    if (cell.formula) cell.due = true;
    return { sheet, r, c, before, after: node?.cloneNode(true) || null };
  }
  xmlCell(sheet, r, c) { // the cell in the file, made when it isn't there
    let row = sheet.rows.get(r);
    if (!row) {
      row = sheet.xml.createElementNS(MAIN, "row");
      row.setAttribute("r", r + 1);
      let after = null;
      for (let n = sheet.data.lastElementChild; n; n = n.previousElementSibling) if (Number(n.getAttribute("r")) - 1 < r || !n.hasAttribute("r")) { after = n; break; }
      after ? after.after(row) : sheet.data.prepend(row);
      sheet.rows.set(r, row);
    }
    const have = sheet.at(r, c);
    if (have?.node?.parentNode) return have.node;
    const node = sheet.xml.createElementNS(MAIN, "c");
    node.setAttribute("r", cellName(r, c));
    let after = null;
    for (let k = c - 1; k >= 0 && !after; k--) after = sheet.at(r, k)?.node || null;
    after ? after.after(node) : row.prepend(node);
    return node;
  }
  async write() {
    for (const s of this.sheets) for (const c of s.formulas) {
      if (!c.worked) continue;
      const v = c.value;
      let n = kid(c.node, "v");
      c.worked = false;
      s.touched = true;
      if (c.unsure) { // its last value may be wrong now. Excel works it out when it opens the file
        const area = s.arrays.find((a) => a.of === c), gone = [c];
        if (area) for (let r = area.r1; r <= area.r2; r++) for (let k = area.c1; k <= area.c2; k++) if (s.at(r, k)) gone.push(s.at(r, k));
        if (this.changedOnce) for (const x of gone) { kid(x.node, "v")?.remove(); x.node.removeAttribute("t"); }
        continue;
      }
      if (!n) { n = s.xml.createElementNS(MAIN, "v"); c.node.append(n); }
      n.textContent = v instanceof Wrong ? v.name : typeof v === "boolean" ? Number(v) : typeof v === "string" ? storable(v) : String(v ?? 0);
      const type = v instanceof Wrong ? "e" : typeof v === "boolean" ? "b" : typeof v === "string" ? "str" : null;
      type ? c.node.setAttribute("t", type) : c.node.removeAttribute("t");
    }
    const out = new XMLSerializer(), head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n', put = (path, doc) => this.zip.set(path, head + out.serializeToString(doc.documentElement));
    for (const s of this.sheets) {
      if (s.touched) { await put(s.path, s.xml); s.touched = false; }
      for (const t of s.tables) if (t.touched) { await put(t.path, t.xml); t.touched = false; }
    }
    if (this.styled) await put("xl/styles.xml", this.styles);
    const root = this.main.documentElement;
    let calc = kid(root, "calcPr");
    if (!calc) { calc = this.main.createElementNS(MAIN, "calcPr"); (kid(root, "definedNames") || kid(root, "externalReferences") || kid(root, "sheets")).after(calc); }
    calc.setAttribute("fullCalcOnLoad", "1"); // Excel works everything out itself when it opens the file
    await put("xl/workbook.xml", this.main);
    if (this.zip.has("xl/calcChain.xml")) { // the order Excel worked things out in, which it makes again
      this.zip.delete("xl/calcChain.xml");
      for (const [path, name] of [["xl/_rels/workbook.xml.rels", "Target"], ["[Content_Types].xml", "PartName"]]) {
        const doc = await this.zip.xml(path);
        for (const n of [...doc.documentElement.children]) if (n.getAttribute(name)?.endsWith("calcChain.xml")) n.remove();
        await put(path, doc);
      }
    }
    return this.zip.write();
  }
}

const DAY_FIRST = (() => { try { return new Intl.DateTimeFormat().formatToParts(new Date(2024, 4, 6)).filter((p) => ["day", "month", "year"].includes(p.type)).map((p) => p.type); } catch { return ["month", "day", "year"]; } })();
function typed(text) { // what you mean by it: null, text, a number, yes or no, {formula}, {date}, {time} or {share}
  const t = text.trim();
  if (!t) return null;
  if (text[0] === "'") return text.slice(1);
  if (t[0] === "=" && t.length > 1) return { formula: t.slice(1) };
  if (/^(true|false)$/i.test(t)) return t.toLowerCase() === "true";
  const n = t.replace(/^([-+]?)[$€£]\s?/, "$1").replace(/(\d),(?=\d{3}(?!\d))/g, "$1");
  if (/^[-+]?(\d+\.?\d*|\.\d+)(e[-+]?\d+)?$/i.test(n) && !/^[-+]?0\d/.test(n)) return Number.isFinite(Number(n)) ? Number(n) : text;
  if (/^[-+]?(\d+\.?\d*|\.\d+)\s?%$/.test(n)) return { share: +(parseFloat(n) / 100).toPrecision(15) };
  const d = t.match(/^(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?$/), clock = t.match(/^(\d{1,2}):([0-5]\d)(?::([0-5]\d))?$/), own = t.match(/^(\d{1,4})[/.](\d{1,2})[/.](\d{1,4})$/);
  const day = (y, m, d) => { const s = serialOf(y, m, d), at = dateOf(s); return at.getUTCMonth() === m - 1 && at.getUTCDate() === d && s > 60 ? s : null; };
  if (d && day(+d[1], +d[2], +d[3]) !== null && (d[4] || 0) < 24 && (d[5] || 0) < 60) return { date: day(+d[1], +d[2], +d[3]) + ((+d[4] || 0) * 3600 + (+d[5] || 0) * 60 + (+d[6] || 0)) / 86400 };
  if (clock && clock[1] < 24) return { time: (clock[1] * 3600 + clock[2] * 60 + (+clock[3] || 0)) / 86400 };
  if (own) { // in the order of your own language
    const v = Object.fromEntries(DAY_FIRST.map((k, i) => [k, +own[i + 1]])), y = v.year < 100 ? v.year + (v.year < 50 ? 2000 : 1900) : v.year, s = own[DAY_FIRST.indexOf("year") + 1].length !== 3 && day(y, v.month, v.day);
    if (s) return { date: s };
  }
  return text;
}

// ---------------------------------------------------------------- the grid on the page

export async function sheetView({ changed }) {
  let book, before = new Map(), clip = null, now = 0, edit = false, at = { r: 0, c: 0, r2: 0, c2: 0 }, input = null, pending = [], undo = [], redo = [], flash = new Set(), drawn = "";
  let rows = [], tops = [], columns = [];
  const scroller = el("div", { class: "cells", tabindex: "0", role: "grid" }), where = el("span", { class: "where" }), line = el("input", { class: "field", "aria-label": "Cell contents", spellcheck: "false", readonly: true }), tabs = el("div", { class: "sheet-tabs", role: "tablist" }), note = el("p", { class: "hint" });
  const node = el("div", { class: "sheet-view" }, el("div", { class: "cell-line" }, where, line), scroller, el("div", { class: "sheet-foot" }, tabs, note));
  const sheet = () => book.sheets[now];

  function measure() {
    const s = sheet(), more = edit ? [40, 6] : [2, 1];
    rows = []; tops = [0];
    for (let r = 0; r <= Math.min(MOST_ROWS, Math.max(s.lastRow + more[0], edit ? 30 : 12)); r++) {
      const n = s.rows.get(r);
      if (yes(n?.getAttribute("hidden"))) continue;
      rows.push(r);
      tops.push(tops[tops.length - 1] + Math.max(20, Math.round((Number(n?.getAttribute("ht")) || s.height) * 4 / 3)));
    }
    columns = [];
    for (let c = 0; c <= Math.min(MOST_COLUMNS - 1, Math.max(s.lastColumn + more[1], 7)); c++) {
      const k = s.columns.find((k) => c >= k.from && c <= k.to);
      if (!k?.hidden) columns.push([c, Math.max(24, Math.round((k?.width || s.width) * 7 + 5))]);
    }
    const cut = s.lastRow > MOST_ROWS || s.lastColumn >= MOST_COLUMNS;
    note.textContent = [cut && "Only the first " + MOST_ROWS.toLocaleString() + " rows and " + MOST_COLUMNS + " columns are shown.", s.pictures && "Charts and pictures in it aren't shown."].filter(Boolean).join(" ");
  }
  function show(cell) { // the text in a cell, and how it looks
    const v = cell?.value ?? null, x = book.style(cell);
    if (v === null && cell?.formula && cell.unsure) return { text: "=" + forYou(cell.formula), x, later: true };
    if (v === null || v === "") return { text: "", x };
    if (typeof v === "number") { const f = format(isDate(x.code || "") ? v + book.shift : v, x.code); return { text: f.text, color: f.color, x, side: "right" }; }
    if (v instanceof Wrong) return { text: v.name, x, side: "center", wrong: true };
    return typeof v === "boolean" ? { text: v ? "TRUE" : "FALSE", x, side: "center" } : { text: formatText(v, x.code), x };
  }
  function draw(always) {
    if (!book) return;
    const top = scroller.scrollTop, high = scroller.clientHeight || 600, s = sheet();
    let a = Math.max(0, search(tops, top - 400)), b = Math.min(rows.length, search(tops, top + high + 400) + 1);
    for (const m of s.merges) if (m.r1 < rows[a] && m.r2 >= rows[a]) a = Math.max(0, rows.indexOf(m.r1));
    const view = [now, a, b, rows.length, columns.length].join();
    if (!always && view === drawn) return;
    drawn = view;
    const covered = new Set(), spans = new Map(), fixed = rows.filter((r) => r < s.frozen), from = Math.max(a, fixed.length), body = rows.slice(from, b);
    for (const m of s.merges) { // a merged cell is drawn at its first row and column that show, in the fixed part and below it
      const wide = columns.filter(([c]) => c >= m.c1 && c <= m.c2).map(([c]) => c);
      if (wide.length) for (const part of [fixed, body]) {
        const high = part.filter((r) => r >= m.r1 && r <= m.r2);
        if (!high.length) continue;
        spans.set(key(high[0], wide[0]), { m, rows: high.length, columns: wide.length });
        for (const r of high) for (const c of wide) if (r !== high[0] || c !== wide[0]) covered.add(key(r, c));
      }
    }
    const row = (r, height) => {
      const tr = el("tr", {}, el("th", { scope: "row" }, String(r + 1)));
      tr.style.height = height + "px";
      columns.forEach(([c], i) => {
        const id = r * 16384 + c;
        if (covered.has(id)) return;
        const m = spans.get(id), cell = m ? s.at(m.m.r1, m.m.c1) : s.at(r, c), t = show(cell), td = el("td", { "data-r": r, "data-c": c }, t.text), x = t.x, side = x.side && x.side !== "general" && x.side !== "fill" ? x.side.replace("centerContinuous", "center") : t.side;
        if (m) { td.rowSpan = m.rows; td.colSpan = m.columns; }
        if (x.bold) td.style.fontWeight = "600";
        if (x.italic) td.style.fontStyle = "italic";
        if (x.under || x.strike) td.style.textDecoration = [x.under && "underline", x.strike && "line-through"].filter(Boolean).join(" ");
        if (x.size && x.size !== book.base) td.style.fontSize = Math.min(3, x.size / book.base) + "em";
        if (t.color || x.color) td.style.color = t.color || x.color;
        if (x.fill) td.style.backgroundColor = x.fill;
        if (side) td.style.textAlign = side;
        if (x.indent && side !== "right") td.style.paddingLeft = 5 + x.indent * 9 + "px";
        if (x.up === "center") td.style.verticalAlign = "middle"; else if (x.up === "top") td.style.verticalAlign = "top";
        if (x.wrap) td.className = "wraps";
        else if (t.text && typeof cell.value === "string" && !m && (!side || side === "left")) { const next = columns[i + 1] && s.at(r, columns[i + 1][0]); if (!next || next.value === null || next.value === "") td.className = "spills"; }
        else if (t.side === "right" && t.text.length * 7 > columns[i][1] + 6 && !m) { td.textContent = "#".repeat(Math.max(2, Math.floor(columns[i][1] / 9))); td.title = t.text; }
        if (t.wrong) td.classList.add("wrong");
        if (cell?.unsure && cell.formula && (book.touched || t.later) || s.arrays.length && book.touched && s.array(r, c)?.of.unsure) { td.classList.add("unsure"); td.title = "Excel works this out when it opens the file"; }
        if (flash.has(id)) td.classList.add("fresh");
        tr.append(td);
      });
      return tr;
    };
    const gap = (height) => { const tr = el("tr", { class: "gap" }); tr.style.height = height + "px"; return tr; };
    const cols = el("colgroup", {}, el("col", {}), ...columns.map(([, w]) => { const k = el("col", {}); k.style.width = w + "px"; return k; }));
    cols.firstChild.style.width = "46px";
    const table = el("table", { class: "grid" }, cols, el("thead", {}, el("tr", {}, el("th", {}), ...columns.map(([c]) => el("th", { scope: "col" }, letters(c)))), ...fixed.map((r, i) => row(r, tops[i + 1] - tops[i]))),
      el("tbody", {}, gap(tops[from] - tops[fixed.length]), ...body.map((r, i) => row(r, tops[from + i + 1] - tops[from + i])), gap(tops[rows.length] - tops[Math.max(b, from)])));
    table.style.width = columns.reduce((n, [, w]) => n + w, 46) + "px";
    scroller.replaceChildren(table);
    scroller.scrollTop = top;
    mark();
  }
  const search = (list, v) => { let a = 0, b = list.length - 1; while (a < b) { const m = (a + b + 1) >> 1; if (list[m] <= v) a = m; else b = m - 1; } return a; };
  const box = () => ({ r1: Math.min(at.r, at.r2), r2: Math.max(at.r, at.r2), c1: Math.min(at.c, at.c2), c2: Math.max(at.c, at.c2) });
  const nodeAt = (r, c) => scroller.querySelector('td[data-r="' + r + '"][data-c="' + c + '"]');
  function mark() {
    const b = box();
    for (const td of scroller.querySelectorAll("td.on, td.at")) td.classList.remove("on", "at");
    if (b.r1 !== b.r2 || b.c1 !== b.c2) for (const td of scroller.querySelectorAll("td[data-r]")) { const r = +td.dataset.r, c = +td.dataset.c; if (r >= b.r1 && r <= b.r2 && c >= b.c1 && c <= b.c2) td.classList.add("on"); }
    nodeAt(at.r, at.c)?.classList.add("at");
    where.textContent = cellName(at.r, at.c) + (b.r1 !== b.r2 || b.c1 !== b.c2 ? ":" + cellName(at.r2, at.c2) : "");
    if (document.activeElement !== line) line.value = book.text(sheet().at(at.r, at.c));
  }
  function go(r, c, more = false) {
    r = Math.max(0, Math.min(rows[rows.length - 1], r)); c = Math.max(0, Math.min(columns[columns.length - 1][0], c));
    at = more ? { ...at, r2: r, c2: c } : { r, c, r2: r, c2: c };
    const i = rows.indexOf(r), head = scroller.querySelector("thead")?.offsetHeight || 22;
    if (i >= 0 && r >= sheet().frozen) { const y = tops[i] - tops[rows.filter((n) => n < sheet().frozen).length] , low = tops[i + 1] - tops[i]; if (y < scroller.scrollTop) scroller.scrollTop = y; else if (y + low + head > scroller.scrollTop + scroller.clientHeight) scroller.scrollTop = y + low + head - scroller.clientHeight + 14; }
    const k = columns.findIndex(([n]) => n === c), x = columns.slice(0, Math.max(0, k)).reduce((n, [, w]) => n + w, 0), w = columns[k]?.[1] || 60;
    if (x < scroller.scrollLeft) scroller.scrollLeft = x; else if (x + w + 46 > scroller.scrollLeft + scroller.clientWidth) scroller.scrollLeft = x + w + 46 - scroller.clientWidth + 14;
    draw();
    mark();
  }

  // -- changing cells

  function remember(s, r, c, t) { // for putting it into the model's version, when there is one
    if (!pending.length) before = new Map();
    if (!before.has(s.name)) before.set(s.name, s.cells.size < 300000 ? lines(s) : null);
    pending.push({ sheet: s.name, r, c, t, was: book.text(s.at(r, c)) });
  }
  const lines = (s) => { const out = Array.from({ length: s.lastRow + 1 }, () => ""); for (const x of [...s.cells.values()].sort((a, b) => a.r - b.r || a.c - b.c)) if (x.value !== null || x.formula) out[x.r] += x.c + ":" + (x.formula ? "=" + x.formula.replace(/\d+/g, "") : String(x.value instanceof Wrong ? x.value.name : x.value)) + "\t"; return out; };
  function apply(list, own = true) { // [[row, column, text, style]]
    const s = sheet(), done = [];
    try { for (const [r, c, t, look] of list) { if (book.text(s.at(r, c)) === t && look === undefined) continue; const wrong = book.check(s, r, c, t); if (wrong) throw new Error(wrong); remember(s, r, c, t); done.push(book.set(s, r, c, t, look)); } } catch (e) { say(e.message); }
    if (!done.length) return;
    if (own) { undo.push(done); if (undo.length > 200) undo.shift(); redo = []; }
    after();
  }
  function after() { book.touched = book.changedOnce = true; book.settle(() => false); measure(); draw(true); changed(); }
  function step(from, to, way) {
    const list = from.pop();
    if (!list) return;
    to.push(list);
    for (const u of way === "before" ? [...list].reverse() : list) { const s = book.sheets[u.sheet.index], was = book.text(s.at(u.r, u.c)); remember(s, u.r, u.c, ""); book.place(s, u.r, u.c, u[way]?.cloneNode(true) || null, null); Object.assign(pending[pending.length - 1], { t: book.text(s.at(u.r, u.c)), was }); now = s.index; at = { r: u.r, c: u.c, r2: u.r, c2: u.c }; }
    after();
    heads();
  }
  function begin(text) {
    if (!edit || input) return;
    go(at.r, at.c);
    const td = nodeAt(at.r, at.c), cell = sheet().at(at.r, at.c);
    if (!td) return;
    if (cell?.array || sheet().array(at.r, at.c)) return say("This cell is part of an array formula, which can only be changed in Excel.");
    const { r, c } = at, was = book.text(cell);
    input = el("textarea", { class: "typing", rows: "1", spellcheck: "false", "aria-label": cellName(r, c), value: text ?? was });
    const mine = input, end = (keep, dr = 0, dc = 0) => { if (input !== mine) return; const t = mine.value; if (keep === true && t !== was) { const wrong = book.check(sheet(), r, c, t); if (wrong) return say(wrong); } input = null; mine.remove(); td.classList.remove("busy"); if (keep && t !== was) apply([[r, c, t]]); else draw(true); if (dr || dc) { go(r + dr, c + dc); } if (keep !== "left") scroller.focus({ preventScroll: true }); };
    input.addEventListener("keydown", (e) => {
      if (e.isComposing) return;
      if (e.key === "Enter" && !e.altKey) { e.preventDefault(); end(true, e.shiftKey ? -1 : 1); }
      else if (e.key === "Enter") { e.preventDefault(); mine.setRangeText("\n", mine.selectionStart, mine.selectionEnd, "end"); }
      else if (e.key === "Tab") { e.preventDefault(); end(true, 0, e.shiftKey ? -1 : 1); }
      else if (e.key === "Escape") { e.preventDefault(); end(false); }
      e.stopPropagation();
    });
    input.addEventListener("input", () => { line.value = mine.value; mine.style.width = Math.max(td.clientWidth, Math.min(420, mine.value.length * 7.5 + 16)) + "px"; });
    input.addEventListener("blur", () => end("left"));
    input.finish = () => end("left");
    input.style.width = Math.max(td.clientWidth, Math.min(420, input.value.length * 7.5 + 16)) + "px";
    input.style.minHeight = td.clientHeight + "px";
    td.classList.add("busy");
    td.append(input);
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  }
  const area = (f) => { const b = box(), out = []; for (let r = b.r1; r <= b.r2; r++) for (let c = b.c1; c <= b.c2; c++) out.push(f(r, c)); return out; };

  scroller.addEventListener("scroll", () => { if (!input) draw(); });
  new ResizeObserver(() => { if (!input && node.isConnected) draw(); }).observe(scroller);
  scroller.addEventListener("pointerdown", (e) => {
    const td = e.target.closest("td[data-r]");
    if (!td || e.target === input || e.button) return;
    input?.finish();
    go(+td.dataset.r, +td.dataset.c, e.shiftKey);
    scroller.focus({ preventScroll: true });
    e.preventDefault();
    const move = (m) => { const t = document.elementFromPoint(m.clientX, m.clientY)?.closest?.("td[data-r]"); if (t && scroller.contains(t)) { at = { ...at, r2: +t.dataset.r, c2: +t.dataset.c }; mark(); } }, stop = () => { removeEventListener("pointermove", move); removeEventListener("pointerup", stop); };
    addEventListener("pointermove", move); addEventListener("pointerup", stop);
  });
  scroller.addEventListener("dblclick", (e) => { if (e.target.closest("td[data-r]")) begin(); });
  scroller.addEventListener("keydown", (e) => {
    if (input || e.isComposing) return;
    const ctrl = e.ctrlKey || e.metaKey, to = { ArrowUp: [-1, 0], ArrowDown: [1, 0], ArrowLeft: [0, -1], ArrowRight: [0, 1], PageUp: [-20, 0], PageDown: [20, 0] }[e.key];
    const next = (r, c, dr, dc) => { do { r += dr; c += dc; } while (yes(sheet().rows.get(r)?.getAttribute("hidden")) || dc && c > 0 && c < columns[columns.length - 1][0] && !columns.some(([n]) => n === c)); return [r, c]; };
    if (to) { const from = e.shiftKey ? [at.r2, at.c2] : [at.r, at.c]; if (ctrl && to[0] % 20) go(to[0] < 0 ? 0 : sheet().lastRow, from[1], e.shiftKey); else if (ctrl) go(from[0], to[1] < 0 ? 0 : sheet().lastColumn, e.shiftKey); else go(...next(...from, ...to), e.shiftKey); }
    else if (e.key === "Home") { if (ctrl) scroller.scrollTop = 0; go(ctrl ? 0 : at.r, 0, e.shiftKey); }
    else if (e.key === "End") go(ctrl ? sheet().lastRow : at.r, sheet().lastColumn, e.shiftKey);
    else if (e.key === "Tab" && edit) go(at.r, at.c + (e.shiftKey ? -1 : 1));
    else if (e.key === "Enter" && edit) begin();
    else if (e.key === "F2" && edit) begin();
    else if (ctrl && e.key.toLowerCase() === "a") { at = { r: 0, c: 0, r2: Math.max(0, sheet().lastRow), c2: Math.max(0, sheet().lastColumn) }; mark(); }
    else if (ctrl && edit && e.key.toLowerCase() === "z") e.shiftKey ? step(redo, undo, "after") : step(undo, redo, "before");
    else if (ctrl && edit && e.key.toLowerCase() === "y") step(redo, undo, "after");
    else if ((e.key === "Delete" || e.key === "Backspace") && edit) apply(area((r, c) => [r, c, ""]));
    else if (edit && !ctrl && !e.altKey && e.key.length === 1) begin(e.key);
    else return;
    e.preventDefault();
  });
  const copy = (e) => {
    if (input || !scroller.contains(document.activeElement) && document.activeElement !== scroller) return;
    const b = box(), out = [];
    for (let r = b.r1; r <= Math.min(b.r2, Math.max(b.r1, sheet().lastRow)); r++) { const l = []; for (let c = b.c1; c <= b.c2; c++) { const t = show(sheet().at(r, c)).text; l.push(/[\t\n"]/.test(t) ? '"' + t.replace(/"/g, '""') + '"' : t); } out.push(l.join("\t")); }
    e.clipboardData.setData("text/plain", out.join("\n"));
    e.preventDefault();
    const s = sheet(), cut = e.type === "cut" && edit; // and what really is in the cells, for pasting it here
    if ((b.r2 - b.r1 + 1) * (b.c2 - b.c1 + 1) <= 200000) clip = { of: book, text: out.join("\n"), cut, r: b.r1, c: b.c1, cells: Array.from({ length: Math.min(b.r2, Math.max(b.r1, s.lastRow)) - b.r1 + 1 }, (_, i) => Array.from({ length: b.c2 - b.c1 + 1 }, (_, k) => { const x = s.at(b.r1 + i, b.c1 + k); return { t: book.text(x), formula: x?.formula, style: x?.style || 0 }; })) };
    if (e.type === "cut" && edit) apply(area((r, c) => [r, c, ""]));
  };
  scroller.addEventListener("copy", copy); scroller.addEventListener("cut", copy);
  scroller.addEventListener("paste", (e) => {
    if (!edit || input) return;
    e.preventDefault();
    const text = e.clipboardData.getData("text/plain").replace(/\r\n?/g, "\n").replace(/\n$/, ""), rows = [[]];
    let cell = "", quoted = false;
    for (let i = 0; i <= text.length; i++) { const c = text[i]; if (quoted && c === '"' && text[i + 1] === '"') { cell += '"'; i++; } else if (quoted && c === '"') quoted = false; else if (quoted && c !== undefined) cell += c; else if (c === '"' && !cell) quoted = true; else if (c === "\t" || c === "\n" || c === undefined) { rows[rows.length - 1].push(cell); cell = ""; if (c === "\n") rows.push([]); } else cell += c; }
    const b = box(), own = clip?.of === book && clip.text.replace(/\n$/, "") === text ? clip : null, single = rows.length === 1 && rows[0].length === 1;
    if (own) { // formulas move along, unless they were cut
      const fits = (n, k) => (n % k === 0 ? n : k), high = own.cells.length, wide = own.cells[0].length, down = fits(b.r2 - b.r1 + 1, high), across = fits(b.c2 - b.c1 + 1, wide);
      apply(Array.from({ length: down * across }, (_, i) => { const r = b.r1 + Math.floor(i / across), c = b.c1 + i % across, x = own.cells[(r - b.r1) % high][(c - b.c1) % wide]; return [r, c, x.formula && !own.cut ? "=" + forYou(moved(x.formula, r - own.r - (r - b.r1) % high, c - own.c - (c - b.c1) % wide)) : x.t, x.style]; }));
      at = { r: b.r1, c: b.c1, r2: b.r1 + down - 1, c2: b.c1 + across - 1 };
      return mark();
    }
    if (rows.length * rows[0].length > 200000) return say("That's too much to paste at once.");
    apply(single ? area((r, c) => [r, c, rows[0][0]]) : rows.flatMap((l, i) => l.map((t, k) => [b.r1 + i, b.c1 + k, t])));
    if (!single) { at = { r: b.r1, c: b.c1, r2: b.r1 + rows.length - 1, c2: b.c1 + rows[0].length - 1 }; mark(); }
  });
  let own = null; // the cell that the line above is changing
  line.addEventListener("focus", () => { if (edit) own = { now, r: at.r, c: at.c }; });
  const keep = () => { if (own && edit) { const o = own; own = null; if (o.now === now) apply([[o.r, o.c, line.value]]); } own = null; };
  line.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); keep(); scroller.focus(); go(at.r + 1, at.c); } else if (e.key === "Escape") { e.preventDefault(); own = null; scroller.focus(); mark(); } });
  line.addEventListener("blur", () => { keep(); mark(); });

  function heads() {
    tabs.replaceChildren(...book.sheets.filter((s) => !s.hidden).map((s) => el("button", { class: "tab-button", type: "button", role: "tab", "aria-selected": String(s.index === now), onclick: () => { input?.finish(); now = s.index; at = { r: 0, c: 0, r2: 0, c2: 0 }; scroller.scrollTop = scroller.scrollLeft = 0; heads(); measure(); draw(true); } }, s.name)));
  }
  const looks = (b) => { const out = new Map(); for (const s of b.sheets) for (const c of s.cells.values()) if (c.value !== null) out.set(s.name + "!" + (c.r * 16384 + c.c), c.value instanceof Wrong ? c.value.name : c.value); return out; };
  async function load(bytes, again) {
    const fresh = await Book.open(bytes), old = again && book && looks(book);
    const name = book && sheet().name;
    input?.finish();
    book = fresh;
    now = Math.max(0, book.sheets.findIndex((s) => s.name === name && !s.hidden));
    if (book.sheets[now].hidden) now = Math.max(0, book.sheets.findIndex((s) => !s.hidden));
    undo = []; redo = []; flash = new Set();
    if (old) {
      const s = sheet(), mine = looks(book), all = new Set([...old.keys(), ...mine.keys()].filter((k) => k.startsWith(s.name + "!") && old.get(k) !== mine.get(k)));
      if (all.size < 5000) flash = new Set([...all].map((k) => Number(k.slice(s.name.length + 1))));
      setTimeout(() => { flash = new Set(); }, 2500);
    }
    heads(); measure(); draw(true);
  }
  return {
    node, load, dirty: () => pending.length > 0 || !!input || !!own,
    setEdit(on) { if (!on) { input?.finish(); keep(); } edit = on; line.readOnly = !on; measure(); draw(true); if (on) scroller.focus({ preventScroll: true }); },
    async collect() { if (!pending.length) return null; const sent = pending.length; const data = await book.write(); return { data, done: () => pending.splice(0, sent) }; },
    async rebase(bytes) { // The model changed the file as well: your cells are put into its version
      const list = pending, typing = input && { r: at.r, c: at.c, t: input.value };
      if (typing) { input.remove(); input = null; }
      const place = { ...at }, y = scroller.scrollTop, x = scroller.scrollLeft;
      await load(bytes, true);
      let lost = 0, clash = 0;
      const moves = new Map(); // rows that the model moved: where they are now
      const target = (p, s) => {
        if (book.text(s.at(p.r, p.c)) === p.was && !moves.has(p.sheet) && before.get(p.sheet) && lines(s).length === before.get(p.sheet).length) return p.r;
        if (!before.get(p.sheet)) return p.r;
        if (!moves.has(p.sheet)) moves.set(p.sheet, new Map(common(before.get(p.sheet), lines(s))));
        const m = moves.get(p.sheet);
        if (m.has(p.r)) return m.get(p.r);
        for (let i = p.r - 1; i >= 0; i--) if (m.has(i)) return m.get(i) + p.r - i;
        return p.r;
      };
      const places = list.map((p) => { const s = book.sheets.find((s) => s.name === p.sheet); return s && [s, target(p, s)]; }), first = new Set();
      list.forEach((p, i) => {
        if (!places[i]) return void lost++;
        const [s, r] = places[i], id = s.name + key(r, p.c);
        if (!first.has(id) && book.text(s.at(r, p.c)) !== p.was && book.text(s.at(r, p.c)) !== p.t) clash++;
        first.add(id);
        try { book.set(s, r, p.c, p.t); p.r = r; if (s === sheet()) flash.delete(key(r, p.c)); } catch { lost++; }
      });
      book.touched = book.changedOnce = true; book.settle(() => false); measure(); at = place; draw(true); scroller.scrollTop = y; scroller.scrollLeft = x;
      if (typing) begin(typing.t);
      return lost ? lost + (lost === 1 ? " cell that you changed has" : " cells that you changed have") + " no place in the model's version any more, so that is lost." : clash ? "You and the model changed the same " + (clash === 1 ? "cell" : "cells") + ". Yours " + (clash === 1 ? "is" : "are") + " kept." : null;
    },
  };
}
