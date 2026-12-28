// Works out the formulas of a spreadsheet: enough for everyday sheets. What it doesn't know is left as Excel last had it.
export class Unknown extends Error {}
export class Wrong { constructor(name) { this.name = name; } toString() { return this.name; } }
const DIV = new Wrong("#DIV/0!"), NA = new Wrong("#N/A"), VALUE = new Wrong("#VALUE!"), REF = new Wrong("#REF!"), NUM = new Wrong("#NUM!"), NAME = new Wrong("#NAME?");
const bad = (v) => v instanceof Wrong;

export const letters = (n) => { let s = ""; for (n++; n > 0; n = Math.floor((n - 1) / 26)) s = String.fromCharCode(65 + (n - 1) % 26) + s; return s; };
export const column = (s) => [...s.toUpperCase()].reduce((n, c) => n * 26 + c.charCodeAt(0) - 64, 0) - 1;
export const cellAt = (name) => { const m = name.match(/^\$?([A-Za-z]{1,3})\$?(\d+)$/); return m && [Number(m[2]) - 1, column(m[1])]; };
export const cellName = (r, c) => letters(c) + (r + 1);

// ---------------------------------------------------------------- reading a formula

const TOKEN = /\s*(?:(?<num>\d+\.?\d*(?:[eE][-+]?\d+)?|\.\d+(?:[eE][-+]?\d+)?)(?![A-Za-z_.])|(?<str>"(?:[^"]|"")*")|(?<err>#[A-Z0-9\/]+[!?]?)|(?<ref>(?:(?:'(?:[^']|'')+'|[\p{L}_][\p{L}\p{N}_.]*)!)?(?:\$?[A-Za-z]{1,3}\$?\d{1,7}(?::\$?[A-Za-z]{1,3}\$?\d{1,7})?|\$?[A-Za-z]{1,3}:\$?[A-Za-z]{1,3}|\$?\d{1,7}:\$?\d{1,7})(?![\p{L}\p{N}_(.]))|(?<table>[\p{L}_\\][\p{L}\p{N}_.\\]*\[(?:[^\[\]]|\[[^\[\]]*\])*\])|(?<name>[\p{L}_\\][\p{L}\p{N}_.\\]*)|(?<op><=|>=|<>|[-+*\/^&=<>%(),;{}]))/yu;
const trees = new Map();
export function parse(text) { // text: without the = in front
  if (trees.has(text)) return trees.get(text);
  const tokens = [];
  TOKEN.lastIndex = 0;
  while (TOKEN.lastIndex < text.length) {
    if (!text.slice(TOKEN.lastIndex).trim()) break;
    const m = TOKEN.exec(text);
    if (!m) throw new Unknown("a sign");
    const [kind, value] = Object.entries(m.groups).find(([, v]) => v !== undefined), at = kind === "ref" && cellAt(value);
    tokens.push({ kind: at && (at[0] < 0 || at[0] > 1048575 || at[1] > 16383) ? "name" : kind, value }); // YTD2024 is a name, not a cell
  }
  let i = 0;
  const is = (v) => tokens[i]?.kind === "op" && tokens[i].value === v, take = (v) => is(v) && !!++i, need = (v) => { if (!take(v)) throw new Unknown("the way it's written"); };
  const LEVELS = [["=", "<>", "<", ">", "<=", ">="], ["&"], ["+", "-"], ["*", "/"], ["^"]];
  const binary = (level) => {
    if (level === LEVELS.length) return unary();
    let a = binary(level + 1);
    while (tokens[i]?.kind === "op" && LEVELS[level].includes(tokens[i].value)) a = { op: tokens[i++].value, a, b: binary(level + 1) };
    return a;
  };
  const unary = () => { if (take("-")) return { op: "neg", a: unary() }; if (take("+")) return unary(); let a = atom(); while (take("%")) a = { op: "%", a }; return a; };
  const atom = () => {
    const t = tokens[i++];
    if (!t) throw new Unknown("the way it's written");
    if (t.kind === "num") return { value: Number(t.value) };
    if (t.kind === "str") return { value: t.value.slice(1, -1).replace(/""/g, '"') };
    if (t.kind === "err") return { value: new Wrong(t.value) };
    if (t.kind === "ref") return reference(t.value);
    if (t.kind === "table") return { named: t.value };
    if (t.kind === "name") {
      if (take("(")) {
        const args = [];
        if (!is(")")) do args.push(is(",") || is(";") || is(")") ? { value: null } : binary(0)); while (take(",") || take(";"));
        need(")");
        return { call: t.value.toUpperCase().replace(/^_XLFN\.(_XLWS\.)?/, ""), args };
      }
      if (/^(true|false)$/i.test(t.value)) return { value: t.value.toLowerCase() === "true" };
      return { named: t.value };
    }
    if (t.kind === "op" && t.value === "(") { const a = binary(0); need(")"); return a; }
    if (t.kind === "op" && t.value === "{") {
      const rows = [[]];
      while (!take("}")) { if (take(";")) rows.push([]); else if (!take(",")) { const a = unary(); if (a.op === "neg" && "value" in a.a) a.value = -a.a.value; if (!("value" in a)) throw new Unknown("a list"); rows[rows.length - 1].push(a.value); } }
      return { value: rows };
    }
    throw new Unknown("the way it's written");
  };
  const tree = binary(0);
  if (i < tokens.length) throw new Unknown("the way it's written");
  if (trees.size > 20000) trees.clear();
  trees.set(text, tree);
  return tree;
}
function reference(text) {
  const cut = text.lastIndexOf("!"), sheet = cut < 0 ? null : text.slice(0, cut).replace(/^'|'$/g, "").replace(/''/g, "'"), [a, b] = text.slice(cut + 1).replace(/\$/g, "").split(":");
  const at = cellAt(a);
  if (at && !b) return { sheet, r1: at[0], c1: at[1], r2: at[0], c2: at[1], single: true };
  const to = b && cellAt(b);
  if (at && to) return { sheet, r1: Math.min(at[0], to[0]), c1: Math.min(at[1], to[1]), r2: Math.max(at[0], to[0]), c2: Math.max(at[1], to[1]) };
  if (/^\d+$/.test(a)) return { sheet, r1: Math.min(a, b) - 1, r2: Math.max(a, b) - 1, c1: 0, c2: 16383, open: true };
  return { sheet, r1: 0, r2: 1048575, c1: Math.min(column(a), column(b)), c2: Math.max(column(a), column(b)), open: true };
}
// The formula of a shared cell: the first one's, moved down and to the right.
export function moved(text, rows, columns) {
  return text.replace(/"(?:[^"]|"")*"|'(?:[^']|'')+'!|(?<![\p{L}\p{N}_.$])(?:(\$?)([A-Za-z]{1,3})(\$?)(\d{1,7})|(\$?)([A-Za-z]{1,3}):(\$?)([A-Za-z]{1,3})|(\$?)(\d{1,7}):(\$?)(\d{1,7}))(?![\p{L}\p{N}_(.!])/gu, (all, d1, c, d2, r, e1, from, e2, till, f1, top, f2, low) => {
    if (from) { const [a, b] = [[e1, from], [e2, till]].map(([d, l]) => (d ? column(l) : column(l) + columns)); return a < 0 || b < 0 ? "#REF!" : e1 + letters(a) + ":" + e2 + letters(b); }
    if (top) { const [a, b] = [[f1, top], [f2, low]].map(([d, n]) => (d ? Number(n) : Number(n) + rows)); return a < 1 || b < 1 ? "#REF!" : f1 + a + ":" + f2 + b; }
    if (c === undefined) return all;
    const to = [d2 ? Number(r) : Number(r) + rows, d1 ? column(c) : column(c) + columns];
    return to[0] < 1 || to[1] < 0 ? "#REF!" : d1 + letters(to[1]) + d2 + to[0];
  });
}
// A formula as you type it, the way it stands in a file: with commas, and the mark that newer functions need there.
const NEWER = new Set("CONCAT TEXTJOIN IFS SWITCH XLOOKUP XMATCH MAXIFS MINIFS LET LAMBDA UNIQUE SORTBY SEQUENCE RANDARRAY DAYS IFNA XOR FILTER SORT STDEV.S STDEV.P VAR.S VAR.P RANK.EQ RANK.AVG PERCENTILE.INC PERCENTILE.EXC QUARTILE.INC QUARTILE.EXC MODE.SNGL CEILING.MATH FLOOR.MATH NUMBERVALUE ISFORMULA FORMULATEXT AGGREGATE TEXTBEFORE TEXTAFTER TEXTSPLIT VSTACK HSTACK TAKE DROP TOCOL TOROW NORM.DIST NORM.INV NORM.S.DIST NORM.S.INV T.DIST T.TEST COVARIANCE.S COVARIANCE.P".split(" "));
const outside = (text, f) => text.replace(/"(?:[^"]|"")*"|'(?:[^']|'')+'|[^"']+/g, (t) => (/^["']/.test(t) ? t : f(t)));
export const forFile = (text) => { let deep = 0; return outside(text, (t) => t.replace(/[{};]/g, (c) => { if (c === "{") deep++; else if (c === "}") deep--; return c === ";" && !deep ? "," : c; }).replace(/(?<![\p{L}\p{N}_.])([A-Za-z][A-Za-z.]*)(?=\()/gu, (n) => (NEWER.has(n.toUpperCase()) ? (/^(FILTER|SORT)$/i.test(n) ? "_xlfn._xlws." : "_xlfn.") + n.toUpperCase() : n))); };
export const forYou = (text) => outside(text, (t) => t.replace(/_xlfn\.(_xlws\.)?/gi, ""));
export function complete(text) { // can this be a formula? What isn't known here may still be one that Excel knows
  try { parse(text); return true; } catch { /* look closer */ }
  let open = 0;
  const rest = outside(text, (t) => t).replace(/"(?:[^"]|"")*"|'(?:[^']|'')+'/g, "x");
  for (const c of rest) { if (c === "(") open++; if (c === ")" && --open < 0) return false; }
  return !open && !/["']/.test(rest) && /[\[\]@#:!]/.test(rest) && !/[-+*\/^&=<>,(]\s*$|^\s*[*\/^&=<>,)]|[\p{L}\p{N})]\s+[\p{L}\p{N}(]/u.test(rest);
}
export function refsOf(tree, named = () => null, out = [], seen = new Set()) { // every cell or range a formula looks at
  if (!tree || typeof tree !== "object") return out;
  if ("r1" in tree) out.push(tree);
  else if (tree.named) { const n = named(tree.named); if (n && !seen.has(tree.named)) { seen.add(tree.named); refsOf(n, named, out, seen); } }
  else { refsOf(tree.a, named, out, seen); refsOf(tree.b, named, out, seen); for (const a of tree.args || []) refsOf(a, named, out, seen); }
  return out;
}

// ---------------------------------------------------------------- working it out

const DAY = 86400000, EPOCH = Date.UTC(1899, 11, 30);
export const dateOf = (serial) => new Date(EPOCH + Math.round(serial * 86400) * 1000);
export const serialOf = (y, m, d) => (Date.UTC(y, m - 1, d) - EPOCH) / DAY;
const nowSerial = () => { const n = new Date(); return (Date.UTC(n.getFullYear(), n.getMonth(), n.getDate(), n.getHours(), n.getMinutes(), n.getSeconds()) - EPOCH) / DAY; };

let from1904 = false; // whether this workbook counts its days from 1904
export const era = (on) => { from1904 = on; };
const eraOnly = () => { if (from1904) throw new Unknown("dates from 1904"); };
export function numeric(text) { // the number a text stands for, or null. Texts that Excel reads in its own language's way are left to it
  const t = text.trim(), m = t.match(/^([-+]?)[$€£]?(\d{1,3}(?:,\d{3})+(?:\.\d*)?|\d+\.?\d*|\.\d+)((?:e[-+]?\d+)?)\s?(%?)$/i);
  if (m) { const n = Number(m[1] + m[2].replace(/,/g, "") + m[3]); return m[4] ? n / 100 : n; }
  const d = t.match(/^(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?$/), c = t.match(/^(\d{1,2}):(\d{2})(?::(\d{2}))?$/);
  if (d && d[2] >= 1 && d[2] <= 12 && d[3] >= 1 && d[3] <= 31) { eraOnly(); return serialOf(+d[1], +d[2], +d[3]) + ((+d[4] || 0) * 3600 + (+d[5] || 0) * 60 + (+d[6] || 0)) / 86400; }
  if (c) return (c[1] * 3600 + c[2] * 60 + (+c[3] || 0)) / 86400;
  if (/^[-+(]?\W?\d[\d.,/:\s-]*\W?$/.test(t) || /\d/.test(t) && /jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec/i.test(t)) throw new Unknown("a date or number in a text");
  return null;
}
const num = (v) => { // Excel's idea of a number
  if (typeof v === "number") return v;
  if (v === null || v === undefined) return 0;
  if (typeof v === "boolean") return v ? 1 : 0;
  if (bad(v)) throw v;
  const n = numeric(String(v));
  if (n === null) throw VALUE;
  return n;
};
export const str = (v) => { if (bad(v)) throw v; return v === null || v === undefined ? "" : typeof v === "boolean" ? (v ? "TRUE" : "FALSE") : typeof v === "number" ? spelled(v) : String(v); };
const spelled = (v) => { const t = String(+v.toPrecision(15)); if (t.includes("e")) throw new Unknown("a number this large or small as text"); return t; };
const yes = (v) => { if (typeof v === "string") { if (/^true$/i.test(v)) return true; if (/^false$/i.test(v)) return false; throw VALUE; } return num(v) !== 0; };
const one = (v) => { if (!Array.isArray(v)) return v; if (v.length > 1 || v[0]?.length > 1) throw new Unknown("a range where one value belongs"); return v[0]?.[0] ?? null; };
const whole = (v) => Math.trunc(num(one(v)));
const size = (g) => g.full || [g.length, g[0].length]; // a range is only read as far as the sheet goes
const flat = (args) => args.flatMap((a) => (Array.isArray(a) ? a.flat() : [a]));
const numbers = (args) => args.flatMap((a) => (Array.isArray(a) ? a.flat().filter((v) => { if (bad(v)) throw v; return typeof v === "number"; }) : [num(a)]));
const grid = (v) => (Array.isArray(v) ? v : [[v]]);
const order = (a, b) => { // for = < >: numbers come before text, text before yes and no
  const kind = (v) => (typeof v === "number" ? 0 : typeof v === "string" ? 1 : 2);
  if (a === null || a === undefined) a = typeof b === "string" ? "" : typeof b === "boolean" ? false : 0;
  if (b === null || b === undefined) b = typeof a === "string" ? "" : typeof a === "boolean" ? false : 0;
  if (kind(a) !== kind(b)) return kind(a) - kind(b);
  if (typeof a === "string") { a = a.toLowerCase(); b = b.toLowerCase(); }
  else if (typeof a === "number") { a = +a.toPrecision(15); b = +b.toPrecision(15); } // or 0.1 + 0.2 wouldn't be 0.3
  return a < b ? -1 : a > b ? 1 : 0;
};
function wild(rule) { // * and ? stand for anything, ~* for a star. Not as a regular expression: some of those take forever
  const parts = [];
  for (let i = 0, t = rule.toLowerCase(); i < t.length; i++) parts.push(t[i] === "~" && "*?~".includes(t[i + 1] || " ") ? t[++i] : t[i] === "*" ? true : t[i] === "?" ? false : t[i]);
  return { test: (text) => {
    const t = text.toLowerCase();
    let i = 0, p = 0, star = -1, from = 0;
    while (i < t.length) {
      if (p < parts.length && parts[p] !== true && (parts[p] === false || parts[p] === t[i])) { i++; p++; }
      else if (parts[p] === true) { star = p++; from = i; }
      else if (star >= 0) { p = star + 1; i = ++from; }
      else return false;
    }
    while (parts[p] === true) p++;
    return p === parts.length;
  } };
}
let until = Infinity, steps = 0;
export const budget = (ms) => { until = performance.now() + ms; }; // working out formulas stops after this time
function test(rule) { // ">5", "apple*", 3
  rule = one(rule);
  if (typeof rule !== "string") return (v) => (rule === null ? v === 0 : typeof v === typeof rule && v === rule);
  const [, op, rest] = rule.match(/^(<=|>=|<>|=|<|>)?([^]*)$/), n = rest.trim() === "" ? null : numeric(rest);
  if (op === undefined || op === "=" || op === "<>") {
    const like = n === null ? wild(rest) : null, same = (v) => (n !== null ? v === n || (typeof v === "string" && v.trim() !== "" && Number(v) === n) : rest === "" ? v === null || v === "" : typeof v === "string" && like.test(v) || typeof v === "boolean" && like.test(str(v)));
    return op === "<>" ? (v) => !same(v) : same;
  }
  return (v) => { if (n !== null ? typeof v !== "number" : typeof v !== "string") return false; const o = order(v, n ?? rest); return op === "<" ? o < 0 : op === ">" ? o > 0 : op === "<=" ? o <= 0 : o >= 0; };
}
const picked = (pairs) => { const [first] = pairs, all = grid(first[0]), tests = pairs.map(([range, rule]) => [grid(range), test(rule)]); const out = []; if (tests.some(([g]) => String(size(g)) !== String(size(all)))) throw VALUE; out.empty = tests.every(([, t]) => t(null)) ? size(all)[0] * size(all)[1] - all.length * all[0].length : 0; all.forEach((row, r) => row.forEach((_, c) => { if (tests.every(([g, t]) => t(g[r]?.[c] ?? null))) out.push([r, c]); })); return out; };
const pairs = (list) => { const out = []; for (let i = 0; i + 1 < list.length; i += 2) out.push([list[i], list[i + 1]]); if (!out.length) throw VALUE; return out; };
const nth = (v) => { const k = num(one(v)); if (!Number.isInteger(k)) throw new Unknown("a part of a place"); return k; };
const truths = (a) => { const l = flat(a).filter((v) => { if (bad(v)) throw v; return v !== null && typeof v !== "string"; }); if (!l.length) throw VALUE; return l; };
const howMany = (p) => p.length + p.empty;
const valuesAt = (g, places) => places.map(([r, c]) => grid(g)[r]?.[c]).filter((v) => typeof v === "number");
const sum = (l) => l.reduce((a, b) => a + b, 0), mean = (l) => { if (!l.length) throw DIV; return sum(l) / l.length; };
const spread = (l, less) => { if (l.length <= less) throw DIV; const m = mean(l); return sum(l.map((v) => (v - m) ** 2)) / (l.length - less); };
const round = (v, d, how) => { d = Math.trunc(d); const k = 10 ** Math.abs(d), x = d >= 0 ? v * k : v / k, y = Math.sign(x) * how(+Math.abs(x).toPrecision(15)); return d >= 0 ? y / k : y * k; };
const find = (row, wanted, mode) => { // where MATCH finds something
  wanted = one(wanted);
  if (mode === 0) { const t = typeof wanted === "string" ? wild(wanted) : null; return row.findIndex((v) => (t ? typeof v === "string" && t.test(v) : v !== null && order(v, wanted) === 0 && typeof v === typeof wanted)); }
  let at = -1;
  row.forEach((v, i) => { if (v !== null && typeof v === typeof wanted && (mode > 0 ? order(v, wanted) <= 0 : order(v, wanted) >= 0)) at = i; });
  return at;
};
const got = (i) => { if (i < 0) throw NA; return i; };
const ymd = (v) => { eraOnly(); const n = Math.floor(num(one(v))); if (n < 0 || n >= 2958466) throw NUM; const d = dateOf(n); return [d.getUTCFullYear(), d.getUTCMonth() + 1, d.getUTCDate(), d.getUTCDay()]; };
const later = (v, months, last) => { const [y, m, d] = ymd(v), end = new Date(Date.UTC(y, m + Math.trunc(num(one(months))), 0)).getUTCDate(); return serialOf(y, m + Math.trunc(num(one(months))), last ? end : Math.min(d, end)); };
const N = (f) => Object.assign((...a) => f(...a.map((v) => num(one(v)))), { each: true }), S = (f) => Object.assign((...a) => f(...a.map((v) => str(one(v)))), { each: true }), E = (f) => Object.assign(f, { each: true }), L = (f) => (...a) => f(numbers(a));
const real = (v) => { if (!Number.isFinite(v)) throw NUM; return v; };

const F = {
  SUM: L(sum), AVERAGE: L(mean), MIN: L((l) => (l.length ? l.reduce((a, b) => Math.min(a, b)) : 0)), MAX: L((l) => (l.length ? l.reduce((a, b) => Math.max(a, b)) : 0)), PRODUCT: L((l) => l.reduce((a, b) => a * b, l.length ? 1 : 0)),
  COUNT: (...a) => a.reduce((n, v) => n + (Array.isArray(v) ? v.flat().filter((x) => typeof x === "number").length : v === null || typeof v === "number" || typeof v === "boolean" || typeof v === "string" && numeric(v) !== null ? 1 : 0), 0), COUNTA: (...a) => a.reduce((n, v) => n + (Array.isArray(v) ? v.flat().filter((x) => x !== null && x !== undefined).length : 1), 0), COUNTBLANK: (a) => { const g = grid(a), [r, c] = size(g); return r * c - g.flat().filter((v) => v !== null && v !== "").length; },
  MEDIAN: L((l) => { if (!l.length) throw NUM; l.sort((a, b) => a - b); const m = l.length >> 1; return l.length % 2 ? l[m] : (l[m - 1] + l[m]) / 2; }),
  "STDEV.S": L((l) => Math.sqrt(spread(l, 1))), "STDEV.P": L((l) => Math.sqrt(spread(l, 0))), "VAR.S": L((l) => spread(l, 1)), "VAR.P": L((l) => spread(l, 0)),
  LARGE: (a, k) => { const l = numbers([a]).sort((x, y) => y - x); return l[nth(k) - 1] ?? NUM; }, SMALL: (a, k) => { const l = numbers([a]).sort((x, y) => x - y); return l[nth(k) - 1] ?? NUM; },
  "RANK.EQ": (v, a, up) => { const l = numbers([a]), x = num(one(v)); if (!l.includes(x)) throw NA; return 1 + l.filter((n) => (up && yes(one(up)) ? n < x : n > x)).length; },
  ABS: N(Math.abs), INT: N(Math.floor), SIGN: N(Math.sign), SQRT: N((v) => real(Math.sqrt(v))), EXP: N(Math.exp), LN: N((v) => real(Math.log(v))), LOG10: N((v) => real(Math.log10(v))), LOG: N((v, b = 10) => real(Math.log(v) / Math.log(b))), PI: () => Math.PI, POWER: N((a, b) => real(a ** b)),
  MOD: N((a, b) => { if (!b) throw DIV; return a - b * Math.floor(a / b); }), ROUND: N((v, d = 0) => round(v, d, Math.round)), ROUNDUP: N((v, d = 0) => round(v, d, Math.ceil)), ROUNDDOWN: N((v, d = 0) => round(v, d, Math.floor)), TRUNC: N((v, d = 0) => round(v, d, Math.floor)),
  CEILING: N((v, s = 1) => { if (v > 0 && s < 0) throw NUM; return (s ? Math.ceil(+(v / s).toPrecision(15)) * s : 0); }), FLOOR: N((v, s = 1) => { if (!s) throw DIV; if (v > 0 && s < 0) throw NUM; return Math.floor(+(v / s).toPrecision(15)) * s; }),
  AND: (...a) => truths(a).every(yes), OR: (...a) => truths(a).some(yes), NOT: (v) => !yes(one(v)), XOR: (...a) => truths(a).filter(yes).length % 2 === 1, TRUE: () => true, FALSE: () => false, NA: () => NA,
  SUMIF: (g, rule, s) => sum(valuesAt(s ?? g, picked([[g, rule]]))), COUNTIF: (g, rule) => howMany(picked([[g, rule]])), AVERAGEIF: (g, rule, s) => mean(valuesAt(s ?? g, picked([[g, rule]]))),
  SUMIFS: (s, ...r) => sum(valuesAt(s, picked(pairs(r)))), COUNTIFS: (...r) => howMany(picked(pairs(r))), AVERAGEIFS: (s, ...r) => mean(valuesAt(s, picked(pairs(r)))),
  MAXIFS: (s, ...r) => { const l = valuesAt(s, picked(pairs(r))); return l.length ? l.reduce((a, b) => Math.max(a, b)) : 0; }, MINIFS: (s, ...r) => { const l = valuesAt(s, picked(pairs(r))); return l.length ? l.reduce((a, b) => Math.min(a, b)) : 0; },
  SUMPRODUCT: (...a) => { if (!a.length) throw VALUE; const g = a.map(grid); let t = 0; if (g.some((x) => String(size(x)) !== String(size(g[0])))) throw VALUE; g[0].forEach((row, r) => row.forEach((_, c) => { t += g.reduce((p, x) => { const v = x[r]?.[c]; if (bad(v)) throw v; return p * (typeof v === "number" ? v : 0); }, 1); })); return t; },
  VLOOKUP: (v, g, n, near) => { const t = grid(g), i = got(find(t.map((r) => r[0]), v, near === undefined || near !== null && yes(one(near)) ? 1 : 0)), c = whole(n); if (c < 1) throw VALUE; if (c > t[0].length) throw REF; return t[i][c - 1] ?? 0; },
  HLOOKUP: (v, g, n, near) => { const t = grid(g), i = got(find(t[0], v, near === undefined || near !== null && yes(one(near)) ? 1 : 0)), r = whole(n); if (r < 1) throw VALUE; if (r > size(t)[0]) throw REF; return t[r - 1]?.[i] ?? 0; },
  XLOOKUP: (v, g, out, none, mode, dir) => { if (mode !== undefined && num(one(mode)) !== 0 && num(one(mode)) !== 2 || dir !== undefined && num(one(dir)) !== 1) throw new Unknown("XLOOKUP like this"); const t = grid(g), o = grid(out), up = t[0].length > 1 && t.length === 1, i = find(up ? t[0] : t.map((r) => r[0]), v, 0); if (i < 0) { if (none === undefined) throw NA; return one(none); } return (up ? o[0][i] : o[i][0]) ?? 0; },
  MATCH: (v, g, mode) => got(find(grid(g).length === 1 ? grid(g)[0] : grid(g).map((r) => r[0]), v, mode === undefined ? 1 : Math.sign(num(one(mode))))) + 1,
  INDEX: (g, r, c) => { const t = grid(g), [high, wide] = size(t); let y = r === null || r === undefined ? 0 : whole(r), x = c === undefined || c === null ? 0 : whole(c); if (c === undefined && high === 1) [y, x] = [1, y]; else if (c === undefined && wide === 1) x = 1; if (y < 0 || x < 0) throw VALUE; if (y > high || x > wide) throw REF; if (y && x) return t[y - 1]?.[x - 1] ?? 0; if (y) return [t[y - 1] || t[0].map(() => null)]; if (x) return t.map((row) => [row[x - 1]]); return t; },
  ROWS: (g) => size(grid(g))[0], COLUMNS: (g) => size(grid(g))[1],
  LEFT: E((t, n) => { if (n !== undefined && whole(n) < 0) throw VALUE; return str(one(t)).slice(0, n === undefined ? 1 : whole(n)); }), RIGHT: E((t, n) => { const s = str(one(t)), k = n === undefined ? 1 : whole(n); if (k < 0) throw VALUE; return k ? s.slice(-k) : ""; }), MID: E((t, a, n) => { if (whole(a) < 1 || whole(n) < 0) throw VALUE; return str(one(t)).substr(whole(a) - 1, whole(n)); }), LEN: S((t) => t.length), TRIM: S((t) => t.trim().replace(/ +/g, " ")), UPPER: S((t) => t.toUpperCase()), LOWER: S((t) => t.toLowerCase()),
  PROPER: S((t) => t.toLowerCase().replace(/(^|[^\p{L}])(\p{L})/gu, (_, a, b) => a + b.toUpperCase())), CONCAT: (...a) => flat(a).map(str).join(""), TEXTJOIN: (d, skip, ...a) => flat(a).map(str).filter((t) => t || !yes(one(skip))).join(str(one(d))), REPT: E((t, n) => { const k = whole(n), s = str(one(t)); if (k < 0 || k * s.length > 32767) throw VALUE; return s.repeat(k); }), EXACT: S((a, b) => a === b),
  VALUE: E((v) => num(one(v))), FIND: E((a, b, n) => { if (n !== undefined && whole(n) < 1) throw VALUE; const i = str(one(b)).indexOf(str(one(a)), n === undefined ? 0 : num(one(n)) - 1); if (i < 0) throw VALUE; return i + 1; }), SEARCH: E((a, b, n) => { const from = n === undefined ? 0 : whole(n) - 1, what = str(one(a)).toLowerCase(), t = str(one(b)).toLowerCase(); if (from < 0) throw VALUE; let i = -1; if (!/[*?~]/.test(what)) i = t.indexOf(what, from); else { if (t.length > 3000) throw new Unknown("a long text"); const w = wild(what + "*"); for (let k = from; k < t.length && i < 0; k++) if (w.test(t.slice(k))) i = k; } if (i < 0) throw VALUE; return i + 1; }),
  SUBSTITUTE: E((t, a, b, n) => { const [s, x, y] = [t, a, b].map((v) => str(one(v))); if (!x) return s; if (n === undefined) return s.split(x).join(y); let k = whole(n), i = -1; if (k < 1) throw VALUE; while (k-- > 0) { i = s.indexOf(x, i + 1); if (i < 0) return s; } return s.slice(0, i) + y + s.slice(i + x.length); }),
  TEXT: E((v, f) => { const y = one(v), x = typeof y === "string" ? numeric(y) ?? y : y ?? 0, code = str(one(f)); if (typeof x === "number" && Math.abs(x) >= 1e15) throw new Unknown("a number this large as text"); if (typeof x === "number" && isDate(code)) { eraOnly(); if (x < 0 || x >= 2958466) throw VALUE; } return typeof x === "number" ? format(x, code).text : str(x); }),
  DATE: N((y, m, d) => { eraOnly(); return serialOf(y < 1900 ? y + 1900 : y, Math.trunc(m), Math.trunc(d)); }), YEAR: E((v) => ymd(v)[0]), MONTH: E((v) => ymd(v)[1]), DAY: E((v) => ymd(v)[2]), WEEKDAY: E((v, t) => { const d = ymd(v)[3], k = t === undefined ? 1 : num(one(t)); if (![1, 2, 3].includes(k)) throw new Unknown("WEEKDAY like this"); return k === 1 ? d + 1 : k === 2 ? (d + 6) % 7 + 1 : (d + 6) % 7; }),
  HOUR: N((v) => dateOf(v).getUTCHours()), MINUTE: N((v) => dateOf(v).getUTCMinutes()), SECOND: N((v) => dateOf(v).getUTCSeconds()), TODAY: () => { eraOnly(); return Math.floor(nowSerial()); }, NOW: () => { eraOnly(); return nowSerial(); }, DAYS: N((a, b) => Math.floor(a) - Math.floor(b)), EDATE: E((v, m) => later(v, m, false)), EOMONTH: E((v, m) => later(v, m, true)),
  PMT: N((r, n, pv, fv = 0, type = 0) => (r ? -(pv * (1 + r) ** n + fv) * r / ((1 + r * type) * ((1 + r) ** n - 1)) : -(pv + fv) / n)), ISBLANK: E((v) => one(v) === null), ISNUMBER: E((v) => typeof one(v) === "number"), ISTEXT: E((v) => typeof one(v) === "string"), ISLOGICAL: E((v) => typeof one(v) === "boolean"),
};
Object.assign(F, { AVERAGEA: undefined, STDEV: F["STDEV.S"], STDEVP: F["STDEV.P"], VAR: F["VAR.S"], VARP: F["VAR.P"], RANK: F["RANK.EQ"], CONCATENATE: F.CONCAT });
const OF_CELLS = new Set("SUM AVERAGE MIN MAX PRODUCT COUNT COUNTA MEDIAN STDEV STDEVP VAR VARP STDEV.S STDEV.P VAR.S VAR.P LARGE SMALL AND OR XOR".split(" ")); // these skip a text in a cell, but not one that is given to them
const WITH_ERRORS = new Set("COUNT COUNTA COUNTBLANK ISBLANK ISNUMBER ISTEXT ISLOGICAL".split(" "));
const SUBTOTALS = [, "AVERAGE", "COUNT", "COUNTA", "MAX", "MIN", "PRODUCT", "STDEV.S", "STDEV.P", "SUM", "VAR.S", "VAR.P"];
const TAKES_ERRORS = { ISERROR: (v) => bad(v), ISERR: (v) => bad(v) && v.name !== "#N/A", ISNA: (v) => bad(v) && v.name === "#N/A" };

// get(ref): the values of a cell (one) or a range (rows). named(name): the tree of a defined name. here: [row, column]
// arrays: whether a range can stand where one value belongs. Else only SUMPRODUCT does that: Excel would take one cell of it.
export function evaluate(tree, get, named, here, arrays = false) {
  const lift = (f) => (a, b) => { // with ranges, for every cell
    if (!Array.isArray(a) && !Array.isArray(b)) return f(a, b);
    if (!arrays) throw new Unknown("a range where one value belongs");
    const x = grid(a), y = grid(b), rows = Math.max(x.length, y.length), columns = Math.max(x[0].length, y[0].length), at = (g, r, c) => g[g.length === 1 ? 0 : r]?.[g[0].length === 1 ? 0 : c] ?? null;
    return Array.from({ length: rows }, (_, r) => Array.from({ length: columns }, (_, c) => { try { return f(at(x, r, c), at(y, r, c)); } catch (e) { if (bad(e)) return e; throw e; } }));
  };
  const OPS = { "+": (a, b) => num(a) + num(b), "-": (a, b) => num(a) - num(b), "*": (a, b) => num(a) * num(b), "/": (a, b) => { if (num(b) === 0) throw DIV; return num(a) / num(b); }, "^": (a, b) => real(num(a) ** num(b)), "&": (a, b) => str(a) + str(b),
    "=": (a, b) => order(a, b) === 0, "<>": (a, b) => order(a, b) !== 0, "<": (a, b) => order(a, b) < 0, ">": (a, b) => order(a, b) > 0, "<=": (a, b) => order(a, b) <= 0, ">=": (a, b) => order(a, b) >= 0 };
  const safe = (t) => { try { return run(t); } catch (e) { if (bad(e)) return e; throw e; } };
  const run = (t) => {
    if (++steps % 256 === 0 && performance.now() > until) throw new Unknown("takes too long");
    if ("value" in t) { if (bad(t.value)) throw t.value; return t.value; }
    if ("r1" in t) return get(t);
    if (t.named) { const n = named(t.named, here); if (!n) throw NAME; return run(n); }
    if (t.op === "neg") return lift((a) => -num(a))(run(t.a), null);
    if (t.op === "%") return lift((a) => num(a) / 100)(run(t.a), null);
    if (t.op) return lift((a, b) => { if (bad(a)) throw a; if (bad(b)) throw b; return OPS[t.op](a, b); })(run(t.a), run(t.b));
    const a = t.args, name = t.call;
    if (!a.length && name !== "ROW" && name !== "COLUMN" && !["PI", "TRUE", "FALSE", "NA", "TODAY", "NOW"].includes(name)) throw new Unknown("nothing in it");
    if (name === "SUBTOTAL") { const k = whole(run(a[0])) % 100, f = SUBTOTALS[k]; if (!f || a.slice(1).some((x) => !("r1" in x) || !get.plain?.(x))) throw new Unknown(name); return run({ call: f, args: a.slice(1) }); }
    if ((name === "SUMIF" || name === "AVERAGEIF") && a[2]) { // the third range only says where it starts
      if (!("r1" in a[2]) || !("r1" in a[0])) throw new Unknown(name);
      const g = a[0];
      return F[name](run(g.single ? { ...g, single: false } : g), run(a[1]), run({ ...a[2], single: false, r2: a[2].r1 + g.r2 - g.r1, c2: a[2].c1 + g.c2 - g.c1, open: g.open }));
    }
    if (name === "IF") { const v = run(a[0]); if (Array.isArray(v) && v.length * v[0].length > 1) throw new Unknown("IF over a range"); return yes(one(v)) ? (a[1] ? run(a[1]) : true) : a[2] ? run(a[2]) : false; }
    if (name === "IFERROR" || name === "IFNA") { const v = one(safe(a[0])); return bad(v) && (name === "IFERROR" || v.name === "#N/A") ? (a[1] ? run(a[1]) : null) : v; }
    if (name === "IFS") { for (let i = 0; i + 1 < a.length; i += 2) if (yes(one(run(a[i])))) return run(a[i + 1]); throw NA; }
    if (name === "SWITCH") { const v = one(run(a[0])); let i = 1; for (; i + 1 < a.length; i += 2) if (order(v, one(run(a[i]))) === 0) return run(a[i + 1]); if (i < a.length) return run(a[i]); throw NA; }
    if (name === "CHOOSE") { const n = Math.trunc(num(one(run(a[0])))); if (!(n >= 1 && n < a.length)) throw VALUE; return run(a[n]); }
    if (name === "ROW") return a[0] ? ("r1" in a[0] ? a[0].r1 + 1 : (() => { throw new Unknown(name); })()) : here[0] + 1;
    if (name === "COLUMN") return a[0] ? ("c1" in a[0] ? a[0].c1 + 1 : (() => { throw new Unknown(name); })()) : here[1] + 1;
    if (TAKES_ERRORS[name]) return TAKES_ERRORS[name](one(safe(a[0])));
    if (!Object.hasOwn(F, name) || !F[name]) throw new Unknown(name);
    const before = arrays;
    if (name === "SUMPRODUCT") arrays = true;
    let given;
    try { given = a.map((x) => { const v = WITH_ERRORS.has(name) ? safe(x) : run(x); return OF_CELLS.has(name) && x.single ? [[v]] : v; }); } finally { arrays = before; }
    if (F[name].each && given.some((v) => Array.isArray(v) && (v.length > 1 || v[0].length > 1))) {
      if (!arrays) throw new Unknown("a range where one value belongs");
      const rows = Math.max(...given.map((v) => (Array.isArray(v) ? v.length : 1))), wide = Math.max(...given.map((v) => (Array.isArray(v) ? v[0].length : 1)));
      return Array.from({ length: rows }, (_, r) => Array.from({ length: wide }, (_, c) => { try { return F[name](...given.map((v) => (Array.isArray(v) ? v[v.length === 1 ? 0 : r]?.[v[0].length === 1 ? 0 : c] ?? null : v))); } catch (e) { if (bad(e)) return e; throw e; } }));
    }
    const v = F[name](...given);
    if (bad(v)) throw v;
    return v;
  };
  let v;
  try { v = safe(tree); if (Array.isArray(v)) v = one(v); } catch (e) { if (e instanceof Unknown || e instanceof Need) throw e; throw new Unknown(String(e)); }
  if (typeof v === "number" && !Number.isFinite(v)) return NUM;
  return v === null || v === undefined ? 0 : v; // a formula never gives an empty cell
}
export class Need extends Error { constructor(cells) { super(); this.cells = cells; } } // these have to be worked out first

// ---------------------------------------------------------------- how a number looks

const BUILT_IN = { 0: "General", 1: "0", 2: "0.00", 3: "#,##0", 4: "#,##0.00", 9: "0%", 10: "0.00%", 11: "0.00E+00", 12: "# ?/?", 13: "# ??/??", 14: "yyyy-mm-dd", 15: "d-mmm-yy", 16: "d-mmm", 17: "mmm-yy", 18: "h:mm AM/PM", 19: "h:mm:ss AM/PM", 20: "h:mm", 21: "h:mm:ss", 22: "yyyy-mm-dd h:mm",
  37: "#,##0;(#,##0)", 38: "#,##0;[Red](#,##0)", 39: "#,##0.00;(#,##0.00)", 40: "#,##0.00;[Red](#,##0.00)", 41: "#,##0", 42: "$#,##0", 43: "#,##0.00", 44: "$#,##0.00", 45: "mm:ss", 46: "[h]:mm:ss", 47: "mm:ss.0", 48: "##0.0E+0", 49: "@" };
export const builtIn = (n) => BUILT_IN[n];
const bare = (f) => f.replace(/"[^"]*"|\\.|_.|\*.|\[[^\]]*\]/g, "");
export const isDate = (f) => /[dmyhs]/i.test(bare(f).replace(/general/gi, "").replace(/am\/pm/gi, "h")) || /\[(h+|m+|s+)\]/i.test(f);
const MONTHS = "January February March April May June July August September October November December".split(" "), WEEK = "Sunday Monday Tuesday Wednesday Thursday Friday Saturday".split(" ");
export const general = (v) => (Number.isInteger(v) && Math.abs(v) < 1e15 ? String(v) : Math.abs(v) >= 1e11 || (v && Math.abs(v) < 1e-9) ? v.toExponential(5).replace(/\.?0+e/, "e").toUpperCase() : String(+v.toPrecision(11)));

const sections = (code) => { const out = [""]; for (const [t] of code.matchAll(/"[^"]*"|\\.|\[[^\]]*\]|[^]/g)) if (t === ";") out.push(""); else out[out.length - 1] += t; return out; };
export function formatText(v, code) { // a text in a cell with this format
  const parts = sections(code || ""), part = parts.length > 3 ? parts[3] : parts.find((p) => bare(p).includes("@"));
  return part === undefined ? v : part.replace(/"([^"]*)"|\\(.)|_.|\*.|\[[^\]]*\]|@/g, (t, a, b) => (t === "@" ? v : a ?? b ?? (t[0] === "_" ? " " : "")));
}
function fraction(n, shape) { // # ?/?
  const m = shape.match(/([#0?]+\s+)?([#0?]+)\/([#0?]+|\d+)/), fixed = /^\d*[1-9]\d*$/.test(m[3]) ? Number(m[3]) : 0, most = 10 ** m[3].length - 1, whole = m[1] ? Math.trunc(n) : 0, rest = Math.abs(n - whole);
  let best = [0, 1, rest];
  for (let d = fixed || 1; d <= (fixed || Math.min(most, 999)); d++) { const a = Math.round(rest * d), off = Math.abs(rest - a / d); if (off < best[2] - 1e-12 || d === fixed) best = [a, d, off]; }
  let [a, d] = best, w = Math.abs(whole);
  if (m[1] && a === d) { w++; a = 0; }
  const sign = n < 0 ? "-" : "";
  return [m, sign + (m[1] ? (a ? (w ? w + " " : "") + a + "/" + d : String(w)) : a + "/" + d)];
}
export function format(v, code) { // {text, color}
  if (!code || /^general$/i.test(code)) return { text: general(v) };
  const parts = sections(code), rules = parts.slice(0, 2).map((p) => p.match(/\[(<=|>=|<>|=|<|>)(-?[\d.]+)\]/));
  let part = parts[0], n = v;
  if (rules.some(Boolean)) {
    const holdsFor = ([, op, x]) => ({ "<": v < x, ">": v > x, "=": v === Number(x), "<=": v <= x, ">=": v >= x, "<>": v !== Number(x) })[op], at = rules.findIndex((r) => r && holdsFor(r));
    part = at >= 0 ? parts[at] : parts[rules[1] ? 2 : 1] ?? parts[0];
  } else if (v < 0 && parts.length > 1) { part = parts[1]; n = -v; } else if (v === 0 && parts.length > 2) part = parts[2];
  const color = part.match(/\[(red|blue|green)\]/i)?.[1].toLowerCase();
  if (isDate(part)) return { text: v < 0 ? "########" : date(v, part), color };
  part = part.replace(/\[\$([^\]-]*)[^\]]*\]/g, '"$1"').replace(/\[[^\]]*\]/g, "").replace(/_./g, " ").replace(/\*./g, "");
  if (/general/i.test(part.replace(/"[^"]*"/g, ""))) return { text: (n < 0 && part !== parts[0] ? "-" : "") + part.replace(/general/i, general(n)).replace(/"([^"]*)"/g, "$1"), color };
  const holes = []; // the text in it, kept apart from the digits
  const shape = part.replace(/"([^"]*)"|\\(.)/g, (_, a, b) => { holes.push(a ?? b); return "\u0001"; });
  const m = shape.match(/[#0?][#0?,]*(?:\.[#0?]*,*)?(?:E[+-]0+)?|\.[#0?]+,*/);
  const fill = (t) => { let i = 0; return t.replace(/\u0001/g, () => holes[i++]); };
  if (!m) return { text: fill(shape).replace("@", general(v)), color };
  const groups = shape.match(/[#0?]+/g);
  if (/[#0?]\s*\/\s*[#0?\d]/.test(shape)) { const [f, text] = fraction(n, shape); return { text: fill(shape.slice(0, f.index) + text + shape.slice(f.index + f[0].length)), color }; }
  if (groups.length > 1 && !/[.,E%]/.test(shape)) { // such as a phone number: the digits are dealt out from the right
    const all = String(Math.abs(Math.round(n))).split("").reverse();
    let left = groups.join("").length, out = "";
    for (const c of [...shape].reverse()) {
      if (!/[#0?]/.test(c)) { out = c + out; continue; }
      left--;
      const d = all.shift();
      out = (left === 0 && all.length ? [...all].reverse().join("") : "") + (d ?? (c === "0" ? "0" : "")) + out;
    }
    return { text: fill((n < 0 ? "-" : "") + out), color };
  }
  const digits = m[0];
  if (/%/.test(shape)) n *= 100;
  n /= 1000 ** (digits.match(/,+(?=\.|$|E)/g) || []).reduce((k, c) => k + c.length, 0);
  const [whole, after = ""] = digits.replace(/,+(?=\.|$|E)/g, "").replace(/E.*/, "").split("."), places = (after.match(/[0#?]/g) || []).length;
  let text;
  if (/E/.test(digits)) { const e = n.toExponential(Math.min(places, 20)).split("e"); text = e[0] + "E" + (e[1][0] === "-" ? "-" : "+") + e[1].slice(1).padStart(2, "0"); }
  else {
    const fixed = Math.abs(round(n, places, Math.round)).toFixed(Math.min(places, 20));
    let [a, b = ""] = fixed.split(".");
    const least = (whole.match(/0/g) || []).length;
    a = a === "0" && !least ? "" : a.padStart(least, "0");
    if (whole.includes(",")) a = a.replace(/\B(?=(\d{3})+$)/g, ",");
    const kept = (after.match(/0/g) || []).length;
    while (b.length > kept && b.endsWith("0")) b = b.slice(0, -1);
    text = a + (b ? "." + b : "");
    if (n < 0 && Number(fixed) !== 0) return { text: "-" + fill(shape.slice(0, m.index) + "\u0002" + shape.slice(m.index + m[0].length)).replace("\u0002", text), color };
  }
  return { text: fill(shape.slice(0, m.index) + "\u0002" + shape.slice(m.index + m[0].length)).replace("\u0002", text), color };
}
function date(v, code) {
  const d = dateOf(v), h = d.getUTCHours(), half = /am\/pm|a\/p/i.test(code), two = (n) => String(n).padStart(2, "0");
  let clock = false;
  return code.replace(/\[\$[^\]]*\]/g, "").replace(/"([^"]*)"|\\(.)|_.|\*.|\[(h+|m+|s+)\]|\[[^\]]*\]|am\/pm|a\/p|yyyy|yy|m{1,5}|d{1,4}|h{1,2}|s{1,2}(?:\.0+)?/gi, (all, quoted, single, total, at, whole) => {
    if (quoted !== undefined) return quoted;
    if (single !== undefined) return single;
    if (total) { clock = true; return String(Math.floor(v * { h: 24, m: 1440, s: 86400 }[total[0].toLowerCase()] + 1e-9)); }
    const k = all.toLowerCase();
    if (/^(_|\*|\[)/.test(k)) return "";
    if (k === "am/pm") return h < 12 ? "AM" : "PM";
    if (k === "a/p") return h < 12 ? "A" : "P";
    if (k[0] === "y") return k === "yy" ? two(d.getUTCFullYear() % 100) : String(d.getUTCFullYear());
    if (k[0] === "d") return [d.getUTCDate(), two(d.getUTCDate()), WEEK[d.getUTCDay()].slice(0, 3), WEEK[d.getUTCDay()]][k.length - 1];
    if (k[0] === "h") { clock = true; const x = half ? h % 12 || 12 : h; return k.length > 1 ? two(x) : String(x); }
    if (k[0] === "s") { clock = false; const x = d.getUTCSeconds(); return k.startsWith("ss") ? two(x) : String(x); }
    if (clock || /^[^a-z]*s/i.test(whole.slice(at + all.length))) { clock = false; return k.length > 1 ? two(d.getUTCMinutes()) : String(d.getUTCMinutes()); }
    const n = d.getUTCMonth();
    return [String(n + 1), two(n + 1), MONTHS[n].slice(0, 3), MONTHS[n], MONTHS[n][0]][k.length - 1];
  });
}
