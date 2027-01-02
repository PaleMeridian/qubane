// A calm editor for Markdown documents that the model writes with you: it looks like the finished text. Blocks you don't touch
// are written back exactly as they were.
import { el, markdown, plain } from "/md.js";
import { icon } from "/icons.js";
import { act, askName, say } from "/ui.js";

// ---------------------------------------------------------------- from the page to Markdown

const clean = (t) => t.replace(/[\u200b\ufeff]/g, "");
const FORMULA = /(\$\$[^$]+\$\$|(?<![\\$\w])\$(?=[^\s$])[^$\n]*[^\s$\\]\$(?![\w$])|\\\([^\n]+?\\\)|\\\[[^\n]+?\\\])/; // typed like one, so meant as one
const signs = (text) => text.split(FORMULA).map((t, i) => (i % 2 ? t : t.replace(/[\\`*_[\]~]/g, (c, at) => (c === "_" && /\w/.test(t[at - 1] || "") && /\w/.test(t[at + 1] || "") ? c : "\\" + c)))).join("");
const BLOCK = /^(P|DIV|H[1-6]|UL|OL|BLOCKQUOTE|PRE|TABLE|HR|SECTION|ARTICLE|LI)$/;
const holds = (n) => [...n.children].some((c) => BLOCK.test(c.tagName));

const styled = (n, name) => n.getAttribute("style")?.match(new RegExp("(?:^|;)\\s*" + name + "\\s*:\\s*([\\w-]+)"))?.[1] || ""; // n.style is empty in pasted text, because of the page's own rules
function inline(node, bare, inside = "") { // bare: without escaping signs that Markdown gives a meaning. inside: the marks around it
  let out = "", last = ""; // last: the mark that was just closed, to go on with it
  for (const n of node.childNodes) {
    if (n.nodeType === 3) { const t = bare ? clean(n.data) : signs(clean(n.data)); if (t) last = ""; out += t; continue; }
    if (n.nodeType !== 1) continue;
    const tag = n.tagName, weight = styled(n, "font-weight"), slope = styled(n, "font-style"), words = (m = "") => inline(n, bare, inside + m);
    const around = (mark) => {
      if (inside.includes(mark === "*" ? "i" : mark)) return void (out += words());
      const [, a, t, b] = words(mark === "*" ? "i" : mark).match(/^(\s*)([^]*?)(\s*)$/);
      if (!t) return void (out += a + b);
      if (last === mark && !a) out = out.slice(0, -mark.length) + t + mark + b; else out += a + mark + t + mark + b;
      last = b ? "" : mark;
    };
    if (n.dataset.raw !== undefined) { // what was typed right beside it may be in it now
      const raw = n.dataset.raw, seen = raw[0] === "\n" ? " " : raw.slice(1), t = clean(n.textContent), say = (t) => (bare ? t : signs(t));
      out += t.startsWith(seen) ? raw + say(t.slice(seen.length)) : t.endsWith(seen) ? say(t.slice(0, -seen.length)) + raw : say(t);
      last = "";
    }
    else if (n.dataset.src !== undefined) { out += clean(n.textContent); last = ""; }
    else if (tag === "BR") out += n.nextSibling ? "\\\n" : ""; // the last one only holds the line open
    else if (tag === "INPUT") continue;
    else if (tag === "CODE") { const t = clean(n.textContent), mark = "`".repeat(Math.max(0, ...[...t.matchAll(/`+/g)].map((m) => m[0].length)) + 1); out += t ? mark + (mark.length > 1 ? " " + t + " " : t) + mark : ""; last = ""; }
    else if ((tag === "B" || tag === "STRONG" || tag === "SPAN" && (Number(weight) >= 600 || weight === "bold")) && weight !== "normal" && weight !== "400") around("**");
    else if ((tag === "I" || tag === "EM" || slope === "italic") && slope !== "normal") around("*");
    else if (["S", "DEL", "STRIKE"].includes(tag)) around("~~");
    else if (tag === "A" && (n.dataset.href || n.getAttribute("href"))) {
      const t = words(), own = clean(n.textContent), to = n.dataset.bare !== undefined && /^https?:\S*$/i.test(own) ? own : n.dataset.href || n.getAttribute("href").replace(/[()\s<>]/g, (c) => "%" + c.charCodeAt(0).toString(16).padStart(2, "0"));
      if (t.trim()) out += own === to && !n.dataset.title && /^https?:/.test(to) ? to : "[" + t + "](" + to + (n.dataset.title || "") + ")";
      last = "";
    } else out += words();
  }
  return out;
}
function list(node, bare) {
  const numbered = node.tagName === "OL", out = [];
  let n = Number(node.getAttribute("start")) || 1, inset = 2;
  for (const li of node.children) {
    if (/^(UL|OL)$/.test(li.tagName)) { out.push(list(li, bare).replace(/^/gm, " ".repeat(inset))); continue; } // some browsers put it beside the item
    const box = li.querySelector(":scope > input[type=checkbox]"), mark = numbered ? n++ + ". " : "- ", parts = [], all = [...li.childNodes], cut = all.findIndex((c) => c.tagName === "LI"), lifted = cut < 0 ? [] : all.slice(cut); // Chrome leaves items in the item they were in
    inset = mark.length;
    let run = el("span");
    const flush = () => { const t = inline(run, bare).trim(); if (t) parts.push([t, false]); run = el("span"); };
    for (const c of cut < 0 ? all : all.slice(0, cut)) if (c.nodeType === 1 && BLOCK.test(c.tagName)) { flush(); parts.push([block(c, bare), !/^(UL|OL)$/.test(c.tagName) && parts.length > 0]); } else run.append(c.cloneNode(true));
    flush();
    const text = parts.filter(([t]) => t).map(([t, loose], i) => (i ? (loose ? "\n\n" : "\n") : "") + t).join("");
    out.push(mark + (box ? (box.checked ? "[x] " : "[ ] ") : "") + text.replace(/\n(?!\n|$)/g, "\n" + " ".repeat(inset)));
    if (lifted.length) { const more = el(node.tagName, { start: numbered ? n : null }, ...lifted.map((c) => c.cloneNode(true))); out.push(list(more, bare)); n += lifted.filter((c) => c.tagName === "LI").length; }
  }
  return out.join("\n");
}
function table(node, bare) {
  const rows = [...node.querySelectorAll("tr")].map((r) => [...r.children].map((c) => (holds(c) ? [...c.childNodes].map((k) => (k.nodeType === 1 ? inline(k, bare) : clean(k.data || ""))).join(" ") : inline(c, bare)).replace(/\\?\n\s*/g, " ").replace(/(?<!\\)\|/g, "\\|").trim()));
  if (!rows.length) return "";
  const width = rows[0].length, line = (r) => "| " + Array.from({ length: Math.max(width, r.length) }, (_, i) => r[i] ?? "").join(" | ") + " |"; // some rows have more cells than the first, which then aren't shown
  const sides = Array.from({ length: width }, (_, i) => { const c = node.querySelector("tr").children[i]?.className || ""; return c.includes("center") ? ":---:" : c.includes("right") ? "---:" : "---"; });
  return [line(rows[0]), "| " + sides.join(" | ") + " |", ...rows.slice(1).map(line)].join("\n");
}
const typed = (node) => { let out = ""; for (const n of node.childNodes) out += n.nodeType === 3 ? n.data : n.tagName === "BR" ? "\n" : n.nodeType === 1 ? (/^(DIV|P)$/.test(n.tagName) && out && !out.endsWith("\n") ? "\n" : "") + typed(n) : ""; return out; }; // what stands in a code block
function block(node, bare) {
  const tag = node.tagName, inner = holds(node);
  if (tag === "UL" || tag === "OL") return list(node, bare);
  if (tag === "HR") return "---";
  if (tag === "TABLE") return table(node, bare);
  if (tag === "PRE") {
    const t = clean(typed(node)).replace(/\n$/, "");
    if (node.dataset.front !== undefined) return "---\n" + t + "\n---";
    const fence = "`".repeat(Math.max(3, ...[...t.matchAll(/`+/g)].map((m) => m[0].length + 1)));
    return fence + (node.dataset.language || "") + "\n" + t + "\n" + fence;
  }
  const parts = () => { // text between the blocks is a paragraph of its own
    const out = [];
    let run = el("span");
    const flush = () => { const t = inline(run, bare).trim(); if (t) out.push(t); run = el("span"); };
    for (const c of node.childNodes) if (c.nodeType === 1 && (BLOCK.test(c.tagName) || c.querySelector("p, div, h1, h2, h3, h4, h5, h6, ul, ol, blockquote, pre, table"))) { flush(); out.push(block(c, bare)); } else run.append(c.cloneNode(true));
    flush();
    return out.filter(Boolean).join("\n\n");
  };
  if (tag === "BLOCKQUOTE") return (inner ? parts() : inline(node, bare).trim()).replace(/^/gm, "> ").replace(/ +$/gm, "");
  if (inner || node.querySelector("p, div, h1, h2, h3, h4, h5, h6, ul, ol, blockquote, pre, table")) return parts();
  if (/^H[1-6]$/.test(tag)) { const t = inline(node, bare).replace(/\\?\n\s*/g, " ").trim(); return t && "#".repeat(Number(tag[1])) + " " + t + (/(^|\s)#+$/.test(t) ? " #" : ""); }
  const t = inline(node, bare).trim();
  const kept = (m, name) => "[" + name.replace(/\\(?=[\\`*_[\]~])/g, "") + "]:"; // "[1]: https://..." says where links elsewhere in the text lead
  return bare ? t : t.replace(/^\\\[([^\n]+?)\\\]:(?=\s)/gm, kept).replace(/^(\s*)(#{1,6}\s|>|[-+]\s|\d+[.)]\s|---+$)/gm, (m, a, b) => a + (/^\d/.test(b) ? b.replace(/[.)]/, "\\$&") : "\\" + b));
}
const same = (text, node) => { const flat = (n) => clean(n.textContent).replace(/\s+/g, " ").trim(), kinds = (l) => l.map((n) => n.tagName + n.querySelectorAll("b, strong, i, em, code, a, li, td, th").length).join(); const got = plain(text, shape).map(([n]) => n); return got.map(flat).join(" ").trim() === flat(node) && (got.length === 1 ? kinds(got) === kinds([node]) : !got.length === !flat(node)); };
function write(node) { // as few escapes as possible: only when the plain way would be read differently
  const simple = block(node, true);
  return same(simple, node) || node.tagName === "PRE" ? simple : block(node, false);
}

// Code blocks come with a frame and buttons, which have no place in an editor.
const codeBox = (text, more = {}) => el("pre", more, text + (!text || text.endsWith("\n") ? "\n" : "")); // or a last empty line wouldn't show
function shape(node) {
  if (node.classList?.contains("codeblock")) return codeBox(node.querySelector("code").textContent, { "data-language": node.querySelector(".language")?.textContent || null });
  if (node.classList?.contains("table")) return node.firstElementChild;
  for (const n of node.querySelectorAll?.(".codeblock, .table") || []) if (node.contains(n)) n.replaceWith(shape(n));
  for (const n of node.querySelectorAll?.("input") || []) n.disabled = false;
  if (node.tagName === "P" && !node.firstChild) node.append(el("br"));
  for (const n of node.querySelectorAll?.("li, td, th") || []) if (!n.textContent && !n.querySelector("br")) n.append(el("br"));
  return node;
}

// ---------------------------------------------------------------- two people, one text

export function common(a, b, out = [], x0 = 0, y0 = 0, x1 = a.length, y1 = b.length) { // which items of a stand in b too, in the same order: pairs of places
  while (x0 < x1 && y0 < y1 && a[x0] === b[y0]) out.push([x0++, y0++]);
  const end = [];
  while (x0 < x1 && y0 < y1 && a[x1 - 1] === b[y1 - 1]) end.push([--x1, --y1]);
  const n = x1 - x0, m = y1 - y0;
  if (n * m <= 4e6) {
    const best = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
    for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) best[i][j] = a[x0 + i] === b[y0 + j] ? best[i + 1][j + 1] + 1 : Math.max(best[i + 1][j], best[i][j + 1]);
    for (let i = 0, j = 0; i < n && j < m;) if (a[x0 + i] === b[y0 + j]) out.push([x0 + i++, y0 + j++]); else if (best[i + 1][j] >= best[i][j + 1]) i++; else j++;
  } else { // too long to compare each with each: first what stands in both only once
    const count = (l, from, to) => { const c = new Map(); for (let i = from; i < to; i++) c.set(l[i], c.has(l[i]) ? -1 : i); return c; }, inA = count(a, x0, x1), inB = count(b, y0, y1), pairs = [];
    for (const [t, i] of inA) if (i >= 0 && inB.get(t) >= 0) pairs.push([i, inB.get(t)]);
    const tails = [], before = []; // the longest chain of them in the same order
    pairs.forEach(([, j], p) => { let lo = 0, hi = tails.length; while (lo < hi) { const mid = (lo + hi) >> 1; if (pairs[tails[mid]][1] < j) lo = mid + 1; else hi = mid; } before[p] = lo ? tails[lo - 1] : -1; tails[lo] = p; });
    const chain = [];
    for (let p = tails[tails.length - 1] ?? -1; p >= 0; p = before[p]) chain.unshift(pairs[p]);
    if (chain.length) { let x = x0, y = y0; for (const [i, j] of [...chain, [x1, y1]]) { common(a, b, out, x, y, i, j); if (i < x1) out.push([i, j]); x = i + 1; y = j + 1; } }
  }
  out.push(...end.reverse());
  return out;
}
function hunks(base, other) { // what became different: lines [from, to) of base are now [at, end) of the other
  const out = [];
  let i = 0, j = 0;
  for (const [n, m] of [...common(base, other), [base.length, other.length]]) { if (n > i || m > j) out.push({ from: i, to: n, at: j, end: m }); i = n + 1; j = m + 1; }
  return out;
}
// Which parts of theirs [from, to) become which parts of yours [from, to). Where both changed the same, yours counts.
export function picks(base, mine, theirs) {
  const a = hunks(base, mine), b = hunks(base, theirs), parts = [], meet = (p, q) => p.from < q.to && q.from < p.to || p.from === q.from && p.from === p.to && q.from === q.to;
  let clash = false, x = 0, y = 0, moved = 0; // moved: from a place in base to the one in theirs
  const pass = (h) => { moved = h.end - h.to; };
  while (x < a.length) {
    while (y < b.length && !meet(b[y], a[x]) && b[y].to <= a[x].from) pass(b[y++]);
    const mineHere = [a[x++]], theirsHere = [], start = moved;
    for (let more = true; more;) {
      more = false;
      while (y < b.length && mineHere.some((m) => meet(m, b[y]))) { theirsHere.push(b[y++]); more = true; }
      while (x < a.length && theirsHere.some((t) => meet(a[x], t))) { mineHere.push(a[x++]); more = true; }
    }
    const all = [...mineHere, ...theirsHere], from = Math.min(...all.map((h) => h.from)), to = Math.max(...all.map((h) => h.to)), f = mineHere[0], l = mineHere[mineHere.length - 1];
    const j = f.at - (f.from - from), je = l.end + (to - l.to), k = from + start;
    if (theirsHere.length) pass(theirsHere[theirsHere.length - 1]);
    const ke = to + moved, own = mine.slice(j, je), other = theirs.slice(k, ke);
    if (own.length === other.length && own.every((t, z) => t === other[z])) continue;
    if (from === to) parts.push([ke, ke, j, je]); // both added something here
    else if (own.length === to - from && other.length === to - from) own.forEach((t, z) => { if (t !== base[from + z] && t !== other[z]) { parts.push([k + z, k + z + 1, j + z, j + z + 1]); clash ||= other[z] !== base[from + z]; } });
    else { parts.push([k, ke, j, je]); clash ||= theirsHere.length > 0; }
  }
  return { parts, clash };
}
export function merge(base, mine, theirs) { // by line, so that a list or a table can change in two places
  const { parts, clash } = picks(base, mine, theirs), lines = [...theirs];
  for (const [a, b, c, d] of [...parts].reverse()) lines.splice(a, b - a, ...mine.slice(c, d));
  return { lines, clash };
}

// ---------------------------------------------------------------- the editor

const FRONT = /^---[ \t]*\n((?:[^\n]*\n)*?)---[ \t]*(?=\n|$)/; // settings at the top of a file, as some programs want them
const front = (text) => { const m = text.match(FRONT); return m && /^[\w-]+\s*:/m.test(m[1]) ? m : null; };
export const withoutFront = (text) => text.slice(front(text)?.[0].length || 0);
function cut(text) { // the blocks of a text, and the empty lines before each
  const top = front(text), out = [], rows = text.split("\n");
  let skip = 0, last = 0;
  if (top) { skip = last = top[0].split("\n").length; out.push({ node: codeBox(top[1].replace(/\n$/, ""), { class: "front", "data-front": "" }), source: top[0], gap: "" }); }
  for (let [node, a, b] of plain(rows.slice(skip).join("\n"), shape)) {
    a += skip; b = Math.min(b + skip, rows.length);
    while (b > a && !rows[b - 1].trim()) b--;
    out.push({ node, source: rows.slice(a, b).join("\n"), gap: rows.slice(last, a).map((r) => r + "\n").join("") });
    last = b;
  }
  out.rest = out.length ? rows.slice(last).map((r) => "\n" + r).join("") : text; // what comes after the last one
  return out;
}
const KINDS = [["P", "Text"], ["H1", "Heading 1"], ["H2", "Heading 2"], ["H3", "Heading 3"], ["BLOCKQUOTE", "Quote"], ["PRE", "Code"]];

export async function docView({ changed }) {
  const page = el("div", { class: "md doc" }), bar = el("div", { class: "doc-bar", hidden: true }), node = el("div", { class: "doc-view" }, bar, page);
  let edit = false, saved = "", draft = null, crlf = false, bom = false, stale = false, composing = false, rest = "\n", known = new Map(); // known: each block's lines, and how it looked then

  const looks = (n) => n.tagName + (n.dataset.language || "") + n.innerHTML + [...n.querySelectorAll("input")].map((i) => i.checked).join("");
  const now = (n) => { const k = known.get(n); return k && k.look === looks(n) ? k.source : write(n); };
  function show(text, fresh) { // fresh: the sources that weren't there before
    let all = [];
    if (!edit) { const top = front(text); page.replaceChildren(...(text.length > 400000 ? [el("pre", { class: "output" }, text)] : [...(top ? [el("pre", { class: "front" }, top[1].replace(/\n$/, ""))] : []), ...markdown(top ? text.slice(top[0].length) : text).childNodes])); if (fresh) all = cut(text); }
    else {
      const s = getSelection(), had = new Map(), here = [...page.childNodes].find((n) => s.anchorNode && n.contains(s.anchorNode));
      all = cut(text);
      // What didn't change stays the same element, so the cursor, the selection and undo are kept.
      for (const n of known.size ? page.children : []) { const t = now(n); if (t) had.set(t, [...(had.get(t) || []), n]); }
      const want = all.map((b) => (b.node = had.get(b.source)?.shift() || b.node)), stay = new Set(want);
      if (known.size && here && !stay.has(here) && !here.textContent.trim() && !want.includes(here)) { // an empty line that you've just begun
        let above = here.previousSibling;
        while (above && !stay.has(above)) above = above.previousSibling;
        want.splice(above ? want.indexOf(above) + 1 : 0, 0, here);
        stay.add(here);
      }
      for (const n of [...page.childNodes]) if (!stay.has(n)) n.remove();
      let at = page.firstChild;
      for (const n of want) if (n === at) at = at.nextSibling; else page.insertBefore(n, at);
      if (!page.firstChild) page.append(el("p", {}, el("br")));
      known = new Map();
      all.forEach((b, i) => known.set(b.node, { source: b.source, gap: b.gap, look: looks(b.node), tag: b.node.tagName, before: all[i - 1]?.node }));
      rest = all.rest;
    }
    if (fresh) { const have = new Set(fresh); all.forEach((b, i) => { if (!have.has(b.source)) (edit ? b.node : page.children[i])?.classList.add("fresh"); }); setTimeout(() => { for (const n of page.querySelectorAll(".fresh")) { n.classList.remove("fresh"); if (!n.className) n.removeAttribute("class"); } }, 2600); }
  }
  function text() { // what the page says now
    let out = "", before = null, end = "", final = null;
    for (const n of known.keys()) final = n;
    for (const n of page.childNodes) {
      if (n.nodeType === 3 ? !n.data.trim() : n.nodeType !== 1) continue;
      const k = known.get(n), kept = k && k.look === looks(n);
      let t = kept ? k.source : n.nodeType === 3 ? signs(clean(n.data)).trim() : write(n);
      if (!t.trim()) continue;
      if (!kept && k?.tag === "P" && n.tagName === "P") t = k.source.match(/^ */)[0] + t; // four spaces make it code, elsewhere
      out += (before ? "\n" : "") + (k && k.tag === n.tagName && k.before === (before || undefined) ? k.gap : before ? k?.gap || "\n" : "") + t;
      before = n;
      end = n === final ? rest : "";
    }
    return out && (out + (end || (saved.endsWith("\n") || !saved ? "\n" : "")));
  }
  const touched = () => { stale = true; changed(); tell(); };

  // -- the buttons
  const command = (name, value) => { page.focus(); document.execCommand(name, false, value); touched(); };
  const here = () => { const s = getSelection(); return s.rangeCount && page.contains(s.anchorNode) ? (s.anchorNode.nodeType === 1 ? s.anchorNode : s.anchorNode.parentElement) : null; };
  const start = (n) => { const r = document.createRange(); r.selectNodeContents(n); r.collapse(true); const s = getSelection(); s.removeAllRanges(); s.addRange(r); };
  function setKind(v) {
    const n = here(), box = n?.closest("pre, blockquote"), s = getSelection();
    page.focus();
    if (!n || n.closest("td, th")) return tell();
    if (box?.tagName === "PRE" && v !== "PRE") { // each part between empty lines becomes a paragraph
      const made = clean(typed(box)).replace(/\n$/, "").split(/\n\s*\n/).map((t) => el(v === "BLOCKQUOTE" ? "blockquote" : v, {}, ...(t ? t.split("\n").flatMap((l, i) => (i ? [el("br"), l] : [l])) : [el("br")])));
      box.replaceWith(...made);
      start(made[0]);
      return touched();
    }
    if (box?.tagName === "BLOCKQUOTE" && v !== "BLOCKQUOTE") {
      const at = [s.anchorNode, s.anchorOffset], inner = holds(box) ? [...box.childNodes] : [el("p", {}, ...box.childNodes)];
      box.replaceWith(...inner);
      if (page.contains(at[0])) s.collapse(...at);
      if (v === "P") return touched();
    }
    if (n.closest("li")) document.execCommand("outdent");
    command("formatBlock", v);
  }
  const kind = el("select", { "aria-label": "Kind of text", onchange: () => setKind(kind.value) }, ...KINDS.map(([v, t]) => el("option", { value: v }, t)));
  const press = (e) => e.preventDefault(); // so the text stays selected
  const button = (name, label, run) => act(name, label, run, { onpointerdown: press });
  const heavy = () => { if (!here()?.closest("h1, h2, h3, h4, h5, h6, pre")) command("bold"); };
  const lined = (name) => { if (here()?.closest("h1, h2, h3, h4, h5, h6")) document.execCommand("formatBlock", false, "P"); if (!here()?.closest("pre, td, th")) command(name); };
  const bold = el("button", { class: "icon letter", type: "button", "aria-label": "Bold", "data-tip": "Bold", onpointerdown: press, onclick: heavy }, el("b", {}, "B")), slanted = button("italic", "Italic", () => { if (!here()?.closest("pre")) command("italic"); }), dots = button("list", "List", () => lined("insertUnorderedList")), numbers = button("list-ordered", "Numbered list", () => lined("insertOrderedList"));
  const mark = button("link", "Link", () => {
    const s = getSelection(), old = here()?.closest("a");
    if (!page.contains(s.anchorNode) || here()?.closest("pre")) return;
    const range = s.getRangeAt(0).cloneRange();
    if (old) range.selectNodeContents(old);
    const again = () => { page.focus(); s.removeAllRanges(); s.addRange(range); };
    askName("Link", old ? old.dataset.href || old.getAttribute("href") || "" : "https://", "Save", (address) => {
      if (!/^(https?:\/\/|mailto:|#|[\w./-])\S*$/.test(address) || /^(javascript|data|vbscript):/i.test(address)) throw new Error("The address must look like https://example.com.");
      setTimeout(() => {
        again();
        if (old?.isConnected) { old.dataset.href = address; delete old.dataset.title; delete old.dataset.bare; if (/^https?:/i.test(address)) old.href = address; else old.removeAttribute("href"); }
        else {
          if (range.collapsed) { document.execCommand("insertText", false, address); const { anchorNode: n, anchorOffset: k } = s; if (n.nodeType === 3 && k >= address.length) s.setBaseAndExtent(n, k - address.length, n, k); }
          document.execCommand("createLink", false, address);
        }
        touched();
      }, 50);
    }, old && el("button", { class: "button wide quiet warn", type: "button", onclick: (e) => { e.target.closest("dialog").close(); setTimeout(() => { if (old.isConnected) { old.replaceWith(...old.childNodes); page.focus(); touched(); } }, 50); } }, "Remove the link"));
  });
  bar.append(kind, bold, slanted, dots, numbers, mark);
  function tell() { // which of them count where you are
    const n = here();
    if (!edit || !n) return;
    const top = n.closest("blockquote") || n.closest("pre, h1, h2, h3, h4, h5, h6, p, li");
    kind.value = KINDS.some(([v]) => v === top?.tagName) ? top.tagName : "P";
    for (const [b, tag] of [[bold, "b, strong"], [slanted, "i, em"], [dots, "ul"], [numbers, "ol"], [mark, "a"]]) b.classList.toggle("on", !!n.closest(tag) && page.contains(n.closest(tag)));
  }
  document.addEventListener("selectionchange", tell);

  // -- typing
  page.addEventListener("compositionstart", () => { composing = true; });
  page.addEventListener("compositionend", () => { composing = false; if (edit) touched(); });
  page.addEventListener("input", (e) => {
    if (!edit) return;
    const li = e.inputType === "insertParagraph" && here()?.closest("li");
    if (li && !li.querySelector("input") && (li.previousElementSibling || li.nextElementSibling)?.classList.contains("task")) { li.classList.add("task"); li.prepend(el("input", { type: "checkbox" })); }
    touched();
  });
  page.addEventListener("change", () => { if (edit) touched(); }); // a tick in a list of tasks
  page.addEventListener("click", (e) => { const a = e.target.closest("a"); if (edit && a) { e.preventDefault(); if ((e.ctrlKey || e.metaKey) && /^https?:/i.test(a.getAttribute("href") || "")) open(a.href, "_blank", "noopener"); } });
  page.addEventListener("keydown", (e) => {
    if (!edit || e.isComposing) return;
    const n = here(), s = getSelection(), ctrl = e.ctrlKey || e.metaKey, pre = n?.closest("pre"), top = n?.closest("p, div, h1, h2, h3, h4, h5, h6, blockquote, pre, li, td, th"), part = (from) => { const r = s.getRangeAt(0).cloneRange(); if (from) r.setStart(top, 0); else r.setEndAfter(top.lastChild || top); return typed(el("div", {}, ...r.cloneContents().childNodes)); };
    if (e.key === " " && s.isCollapsed && top && /^(P|DIV)$/.test(top.tagName) && !top.closest("td, th, li, blockquote")) { // "# ", "- " and the like at the start of a line
      const t = part(true), to = { "#": "H1", "##": "H2", "###": "H3", ">": "BLOCKQUOTE", "```": "PRE", "-": "insertUnorderedList", "*": "insertUnorderedList", "1.": "insertOrderedList" }[t];
      if (to) { e.preventDefault(); for (let i = 0; i < t.length; i++) document.execCommand("delete"); if (to.startsWith("insert")) document.execCommand(to); else document.execCommand("formatBlock", false, to); touched(); }
    } else if (e.key === "Enter" && pre) { // on an empty last line it leaves the code
      e.preventDefault();
      if (!e.shiftKey && !pre.classList.contains("front") && s.isCollapsed && part(true).endsWith("\n") && !part(false).trim()) { document.execCommand("delete"); const p = el("p", {}, el("br")); pre.after(p); start(p); touched(); } else document.execCommand("insertText", false, "\n");
    } else if (e.key === "Enter" && !e.shiftKey && s.isCollapsed && (/^H[1-6]$/.test(top?.tagName) && !part(false).trim() || n?.closest("blockquote") && !part(true).trim() && !part(false).trim())) { // what follows a heading is text, and an empty line leaves a quote
      e.preventDefault();
      const p = el("p", {}, el("br")), quote = n.closest("blockquote");
      (quote || top).after(p);
      if (quote) { if (top === quote || quote.children.length < 2) quote.remove(); else top.remove(); }
      start(p); touched();
    } else if (e.key === "Enter" && n?.closest("td, th")) e.preventDefault(); // a table has no lines within a cell
    else if (e.key === "Tab" && n?.closest("td, th")) {
      e.preventDefault();
      const cell = n.closest("td, th"), all = [...cell.closest("table").querySelectorAll("td, th")], next = all[all.indexOf(cell) + (e.shiftKey ? -1 : 1)];
      if (next) { const r = document.createRange(); r.selectNodeContents(next); s.removeAllRanges(); s.addRange(r); }
      else if (!e.shiftKey) { const row = el("tr", {}, ...[...cell.parentNode.children].map((c) => el("td", { class: c.className || null }, el("br")))); (cell.closest("table").tBodies[0] || cell.closest("table")).append(row); start(row.firstChild); touched(); }
    } else if (e.key === "Tab" && n?.closest("li")) { e.preventDefault(); command(e.shiftKey ? "outdent" : "indent"); }
    else if (e.key === "Tab" && pre) { e.preventDefault(); document.execCommand("insertText", false, "    "); }
    else if (ctrl && e.key.toLowerCase() === "b") { e.preventDefault(); heavy(); }
    else if (ctrl && e.key.toLowerCase() === "k") { e.preventDefault(); mark.click(); }
    else if (ctrl && e.key.toLowerCase() === "u") e.preventDefault(); // Markdown has no underlining
    else if (/^Arrow(Down|Right)$/.test(e.key) && !e.shiftKey && top && !page.lastElementChild.matches("p, h1, h2, h3, h4, h5, h6") && page.lastElementChild.contains(top) && s.isCollapsed) { // a way out below a table, a list or code at the very end
      const all = page.lastElementChild.querySelectorAll("li, tr"), last = all.length ? all[all.length - 1] : page.lastElementChild;
      if (last.contains(top) && !part(false).trim() && (e.key === "ArrowDown" || !top.matches("td, th") || !top.nextElementSibling)) { e.preventDefault(); const p = el("p", {}, el("br")); page.append(p); start(p); p.scrollIntoView({ block: "nearest" }); }
    }
  });
  node.addEventListener("pointerdown", (e) => { // below the end of a document that ends with a table, a list or code
    if (!edit || e.target !== page && e.target !== node || !page.lastElementChild || e.clientY < page.lastElementChild.getBoundingClientRect().bottom || page.lastElementChild.matches("p, h1, h2, h3, h4, h5, h6")) return;
    e.preventDefault();
    const p = el("p", {}, el("br"));
    page.append(p);
    page.focus({ preventScroll: true });
    start(p);
  });
  function put(data) { // pasted or dropped
    const html = data.getData("text/html"), text = data.getData("text/plain").replace(/\r\n?/g, "\n"), at = here();
    if (at?.closest("pre, td, th") || !html && !text.includes("\n")) return document.execCommand("insertText", false, at?.closest("td, th") ? text.trim().replace(/\s*\n\s*/g, " ").replace(/\t/g, " ") : text);
    let source = text;
    if (html) { // only what Markdown can say comes along
      const d = new DOMParser().parseFromString(html, "text/html");
      for (const n of d.querySelectorAll("script, style, head, meta, title, img, svg, button, input, template")) n.remove();
      for (const n of d.querySelectorAll("a[href]")) if (!/^(https?:|mailto:)/i.test(n.getAttribute("href"))) n.removeAttribute("href");
      const walk = document.createTreeWalker(d.body, 4);
      for (let n; (n = walk.nextNode());) if (!n.parentElement.closest("pre")) n.data = n.data.replace(/\s+/g, " ");
      source = block(el("div", {}, ...d.body.childNodes), false) || text;
    }
    const nodes = plain(source, shape).map(([n]) => n);
    if (!nodes.length) return;
    if (nodes.length === 1 && nodes[0].tagName === "P") return document.execCommand("insertHTML", false, nodes[0].innerHTML);
    // Several blocks: put in as they are. The browser would squeeze them into the block the cursor is in.
    const s = getSelection();
    if (!s.isCollapsed) document.execCommand("delete");
    const n = here(), top = n === page ? page.childNodes[s.anchorOffset] || page.lastChild : [...page.childNodes].find((c) => c.contains(s.anchorNode));
    if (top && n.closest("li, blockquote")) document.execCommand("insertHTML", false, nodes.map((n) => n.outerHTML).join(""));
    else if (!top) page.append(...nodes);
    else {
      const r = s.getRangeAt(0).cloneRange();
      r.setEndAfter(top.lastChild || top);
      const tail = top.cloneNode(false);
      tail.append(r.extractContents());
      top.after(...nodes, ...(tail.textContent.trim() ? [tail] : []));
      if (!top.textContent.trim()) top.remove();
    }
    const last = nodes[nodes.length - 1];
    if (last.isConnected) { s.selectAllChildren(last); s.collapseToEnd(); last.scrollIntoView({ block: "nearest" }); }
    touched();
  }
  page.addEventListener("paste", (e) => { if (edit) { e.preventDefault(); put(e.clipboardData); } });
  page.addEventListener("beforeinput", (e) => { if (edit && e.inputType === "insertFromDrop" && e.dataTransfer) { e.preventDefault(); const r = e.getTargetRanges()[0]; if (r) getSelection().setBaseAndExtent(r.startContainer, r.startOffset, r.endContainer, r.endOffset); put(e.dataTransfer); } });

  const place = () => { // where the cursor is: the block, and what stands before it there
    const s = getSelection(), top = [...page.childNodes].findIndex((n) => n.contains(s.anchorNode));
    if (top < 0 || !s.rangeCount) return null;
    const r = document.createRange(); r.setStart(page.childNodes[top], 0); r.setEnd(s.anchorNode, s.anchorOffset);
    return { top, node: s.anchorNode, text: page.childNodes[top].textContent, at: r.toString().length };
  };
  const back = (p) => { // only when its block had to be drawn again
    if (!p || p.node.isConnected && page.contains(p.node)) return;
    const all = [...page.children], before = p.text.slice(Math.max(0, p.at - 24), p.at), near = all.map((n, i) => [n, Math.abs(i - p.top)]).sort((a, b) => a[1] - b[1]).map(([n]) => n);
    const n = near.find((x) => x.textContent === p.text) || near.find((x) => before.length > 3 && x.textContent.includes(before)) || near[0];
    if (!n) return;
    let left = Math.min(p.at, n.textContent.length);
    if (n.textContent !== p.text && before && n.textContent.includes(before)) { let best = -1; for (let i = n.textContent.indexOf(before); i >= 0; i = n.textContent.indexOf(before, i + 1)) if (best < 0 || Math.abs(i + before.length - p.at) < Math.abs(best - p.at)) best = i + before.length; left = best; }
    const walk = document.createTreeWalker(n, 4);
    let t;
    while ((t = walk.nextNode())) { if (left <= t.length) break; left -= t.length; }
    page.focus({ preventScroll: true });
    const s = getSelection();
    t ? s.collapse(t, left) : s.collapse(n, 0);
  };
  const sources = (t) => cut(t).map((b) => b.source), read = (bytes) => { let t; try { t = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes); } catch { throw new Error("This file isn't UTF-8 text, so it can only be read here."); } if (/\r(?!\n)/.test(t)) throw new Error("This file has line breaks in it that would be lost by editing, so it can only be read here."); bom = t[0] === "\ufeff"; if (bom) t = t.slice(1); crlf = t.includes("\r\n") && !/(^|[^\r])\n/.test(t); return crlf ? t.replace(/\r\n/g, "\n") : t; };
  const view = {
    node, dirty: () => stale, busy: () => composing, fixed: "", // why it can't be edited
    async load(bytes, again) {
      const old = again ? sources(saved) : null, p = edit && again && page.contains(document.activeElement) ? place() : null;
      try { saved = read(bytes); view.fixed = ""; } catch (e) { if (again && edit) throw e; view.fixed = e.message; saved = new TextDecoder().decode(bytes); } // saving would damage it
      stale = false;
      draft = null;
      show(saved, old);
      back(p);
    },
    setEdit(on) {
      if (!on && stale) draft = text(); // not saved yet
      if (on === edit) return;
      edit = on;
      known = new Map();
      bar.hidden = !on;
      if (on) document.execCommand("defaultParagraphSeparator", false, "p");
      page.contentEditable = on ? "true" : "inherit";
      if (on) page.replaceChildren();
      show(draft ?? saved);
      if (on) { draft = null; page.focus({ preventScroll: true }); tell(); }
    },
    async collect() {
      if (!stale || composing) return null;
      const t = edit ? text() : draft ?? saved, was = saved;
      stale = false;
      if (t === was) { draft = null; return null; }
      return { data: new TextEncoder().encode((bom ? "\ufeff" : "") + (crlf ? t.replace(/\n/g, "\r\n") : t)), done: () => { saved = t; if (!stale) draft = null; }, failed: () => { stale = true; } };
    },
    async rebase(bytes) {
      const mine = edit ? text() : draft ?? saved, base = saved, p = edit ? place() : null, theirs = read(bytes);
      const m = merge(base.split("\n"), mine.split("\n"), theirs.split("\n")), all = m.lines.join("\n");
      saved = theirs;
      stale = true;
      if (!edit) draft = all;
      show(all, sources(mine));
      back(p);
      return m.clash ? "You and the model changed the same part. Yours is kept." : null;
    },
    text: () => (edit ? text() : draft ?? saved),
    onclose: () => document.removeEventListener("selectionchange", tell),
  };
  return view;
}
