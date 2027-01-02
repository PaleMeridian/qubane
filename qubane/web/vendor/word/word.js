// Shows a Word document for Qubane's page, and lets you change the text in it. It runs in a sandbox: it gets the file's bytes,
// gives back new ones, and can reach nothing else. The drawing is docx-preview's. Your changes go into the document's own
// XML, one paragraph at a time, so everything else in the file stays as it was.
"use strict";
const W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main", ATOM = "\ufffc";
let zip = null, main = "", xml = null, styles = null, page = null, editing = false, base = [], undo = [], redo = [], open = null, dirty = false;
const xOf = new WeakMap(); // a paragraph on the page -> the same one in the file
const tag = (n, name) => n.nodeType === 1 && n.namespaceURI === W && n.localName === name;
const kid = (n, name) => [...(n?.children || [])].find((c) => tag(c, name)) || null;
const all = (doc) => [...doc.getElementsByTagNameNS(W, "p")];
const attr = (n, name) => n?.getAttributeNS(W, name) || "";

// ---------------------------------------------------------------- one paragraph as a row of characters, in the file and on the page

const THROUGH = ["ins", "moveTo", "hyperlink", "smartTag", "fldSimple", "sdt", "sdtContent", "bdo", "dir", "customXml"], GONE = ["del", "moveFrom"]; // around what is shown, and around what isn't
const inside = (n) => (tag(n, "sdt") ? kid(n, "sdtContent") : n);
function inFile(p) { // [{node, kind: text, tab, br, atom, dash or mark, text}]. A mark has no length: where a field begins and ends, a page break
  const out = [];
  let result = 0; // in what a field shows: Word writes that anew now and then, so nothing of yours goes in there
  const walk = (n, field) => {
    for (const c of n.children) {
      if (tag(c, "r")) {
        for (const t of c.children) {
          const put = (kind, text, more) => out.push({ node: t, run: c, kind, text, field, fixed: !!field || result > 0, ...more });
          if (tag(t, "t")) put("text", t.textContent);
          else if (tag(t, "tab")) put("tab", "\t");
          else if (tag(t, "noBreakHyphen")) put("dash", "\u2011");
          else if (tag(t, "br") && ["", "textWrapping"].includes(attr(t, "type"))) put("br", "\n");
          else if (tag(t, "drawing") || tag(t, "pict") || tag(t, "object") || tag(t, "sym") || tag(t, "footnoteReference") || tag(t, "endnoteReference") || t.localName === "AlternateContent") put("atom", ATOM);
          else if (tag(t, "fldChar")) { const type = attr(t, "fldCharType"); if (type === "end") result = Math.max(0, result - 1); put("mark", "", { mark: type, fixed: true }); if (type === "begin") result++; }
          else if (["instrText", "br", "lastRenderedPageBreak", "annotationRef", "delText", "delInstrText", "commentReference"].some((name) => tag(t, name))) put("mark", "", { mark: t.localName, fixed: true });
          else if (!tag(t, "rPr")) put("strange", "\u0000");
        }
      } else if (THROUGH.some((name) => tag(c, name))) { const i = inside(c); if (i) walk(i, tag(c, "fldSimple") || tag(c, "hyperlink") ? c : field); }
      else if (c.localName === "oMath" || c.localName === "oMathPara") out.push({ node: c, kind: "atom", text: ATOM });
      else if (!GONE.some((name) => tag(c, name)) && c.getElementsByTagNameNS(W, "t").length) out.push({ node: c, kind: "strange", text: "\u0000" });
    }
  };
  walk(p, null);
  return out;
}
function dead(p, before) { // fields that show nothing any more, because you deleted all of it
  const shown = (l) => { const out = new Map(); let open = []; for (const i of l) { if (i.mark === "begin") { open.push(i.node); out.set(i.node, { text: "", marks: [i.node] }); } else if (open.length) { const o = out.get(open[open.length - 1]); if (i.mark) o.marks.push(i.node); else o.text += i.text; if (i.mark === "end") { o.whole = true; open.pop(); } } if (i.field && !i.mark) { const o = out.get(i.field) || out.set(i.field, { text: "", marks: [i.field], whole: true }).get(i.field); o.text += i.text; } } return out; };
  const was = shown(before);
  for (const [k, o] of shown(inFile(p))) if (o.whole && !o.text && was.get(k)?.text) for (const n of o.marks) n.remove();
  prune(p);
}
function onPage(p) {
  const out = [];
  const walk = (n) => {
    for (const c of n.childNodes) {
      if (c.nodeType === 3) { const link = c.parentNode.closest("a"); out.push({ node: c, kind: "text", text: c.data, link, fixed: !!link }); }
      else if (c.nodeType !== 1 || c.dataset?.fill) continue;
      else if (c.dataset?.tab) out.push({ node: c, kind: "tab", text: "\t" });
      else if (c.tagName === "BR") out.push({ node: c, kind: "br", text: "\n" });
      else if (c.dataset?.atom || c.namespaceURI !== "http://www.w3.org/1999/xhtml") out.push({ node: c, kind: "atom", text: ATOM });
      else walk(c);
    }
  };
  walk(p);
  return out;
}
const say = (items) => items.map((i) => i.text).join("");
const seen = (items) => say(items).replace(/\r?\n/g, "\n");

// Where new text goes: into the text just before it, so that it looks the same. Else the first text there is.
function nest(items, at) {
  let from = 0, best = null;
  for (const i of items) { const end = from + i.text.length; if (i.kind === "text" && from < at && end >= at && (!i.fixed || end > at)) return [i, at - from]; from = end; }
  from = 0;
  for (const i of items) { if (i.kind === "text" && !i.fixed && from === at) { if (i.text) return [i, 0]; best ??= [i, 0]; } from += i.text.length; }
  return best;
}
function cutOut(items, a, b, shorten) {
  let from = 0;
  for (const i of items) {
    const end = from + i.text.length, x = Math.max(a, from), y = Math.min(b, end);
    if (x < y) { if (i.kind === "text") shorten(i, x - from, y - from); else i.node.remove(); }
    from = end;
  }
}
const pieces = (text) => text.split(/([\n\t])/).filter((t) => t !== "");

function putFile(p, a, b, text) {
  const make = (name, t) => { const n = xml.createElementNS(W, "w:" + name); if (t !== undefined) { n.textContent = t; n.setAttributeNS("http://www.w3.org/XML/1998/namespace", "xml:space", "preserve"); } return n; };
  const all = inFile(p);
  cutOut(all, a, b, (i, x, y) => { i.node.textContent = i.text.slice(0, x) + i.text.slice(y); i.node.setAttributeNS("http://www.w3.org/XML/1998/namespace", "xml:space", "preserve"); });
  if (b > a) dead(p, all.map((i) => ({ ...i })));
  if (!text) return;
  let items = inFile(p), at = nest(items, a);
  if (!at) { // no text here yet: it comes right after what stands before it, or in a run of its own
    let from = 0, beside = null;
    for (const i of items) { if (from < a || i.mark === "end" && from === a && beside?.fixed) beside = i; from += i.text.length; }
    const t = make("t", "");
    if (beside?.run && !beside.fixed) beside.node.after(t);
    else {
      const r = make("r"), look = beside?.field && tag(beside.field, "hyperlink") ? null : kid(beside?.run, "rPr") || kid(kid(p, "pPr"), "rPr");
      if (look) { const mine = make("rPr"); for (const c of look.children) if (!["ins", "del", "moveFrom", "moveTo"].includes(c.localName)) mine.append(c.cloneNode(true)); r.append(mine); }
      r.append(t);
      const first = [...p.children].find((c) => !tag(c, "pPr") && !tag(c, "bookmarkStart"));
      if (beside) (beside.field || beside.run || beside.node).after(r); else if (first) first.before(r); else p.append(r);
    }
    at = [{ node: t, text: "" }, 0];
  }
  const [i, k] = at, parts = pieces(text);
  if (parts.every((t) => t !== "\n" && t !== "\t")) { i.node.textContent = i.text.slice(0, k) + text + i.text.slice(k); i.node.setAttributeNS("http://www.w3.org/XML/1998/namespace", "xml:space", "preserve"); return; }
  const fresh = parts.map((t) => (t === "\n" ? make("br") : t === "\t" ? make("tab") : make("t", t)));
  i.node.before(...(k ? [make("t", i.text.slice(0, k))] : []), ...fresh, ...(k < i.text.length ? [make("t", i.text.slice(k))] : []));
  i.node.remove();
}
function putPage(p, a, b, text) {
  for (const n of p.querySelectorAll("[data-fill]")) n.remove();
  cutOut(onPage(p), a, b, (i, x, y) => i.node.deleteData(x, y - x));
  if (text) {
    let at = nest(onPage(p), a);
    if (!at) { const t = document.createTextNode(""), items = onPage(p); let from = 0, beside = null; for (const i of items) { if (from < a) beside = i.link || i.node; from += i.text.length; } const s = document.createElement("span"); s.append(t); beside ? beside.after(s) : p.prepend(s); at = [{ node: t, text: "" }, 0]; }
    const [i, k] = at, parts = pieces(text);
    if (parts.every((t) => t !== "\n" && t !== "\t")) i.node.insertData(k, text);
    else {
      const fresh = parts.map((t) => { if (t === "\n") return document.createElement("br"); if (t === "\t") return tab(); return document.createTextNode(t); });
      const rest = i.node.splitText(k);
      rest.before(...fresh);
    }
  }
  fill(p);
}
const tab = () => { const s = document.createElement("span"); s.textContent = "\u2003"; s.dataset.tab = "1"; s.contentEditable = "false"; return s; };
function fill(p) { // an empty paragraph, or an empty last line, has no height without this
  for (const n of p.querySelectorAll("[data-fill]")) n.remove();
  const t = say(onPage(p));
  if (!t || t.endsWith("\n")) { const br = document.createElement("br"); br.dataset.fill = "1"; p.append(br); }
}

// ---------------------------------------------------------------- changing

const paras = () => [...page.querySelectorAll("[data-p]")];
const keep = (p) => ({ dom: p.cloneNode(true), x: xOf.get(p).cloneNode(true) });
function wake(u) { const dom = u.dom.cloneNode(true), x = u.x.cloneNode(true); dom.classList.remove("fresh"); xOf.set(dom, x); return dom; }
function place(p, at) { // the cursor
  const items = onPage(p), s = getSelection();
  let from = 0;
  if (!at) return items[0]?.kind === "text" ? s.collapse(items[0].node, 0) : s.collapse(p, 0);
  for (const [n, i] of items.entries()) {
    if (from < at && from + i.text.length >= at) {
      if (i.kind === "text") return s.collapse(i.node, at - from);
      return items[n + 1]?.kind === "text" ? s.collapse(items[n + 1].node, 0) : s.collapse(i.node.parentNode, [...i.node.parentNode.childNodes].indexOf(i.node) + 1);
    }
    from += i.text.length;
  }
  s.selectAllChildren(p); s.collapseToEnd();
}
const paraOf = (n) => (n?.nodeType === 1 ? n : n?.parentElement)?.closest?.("[data-p]") || null;
function offset(p, node, at) { const r = document.createRange(); r.selectNodeContents(p); try { r.setEnd(node, at); } catch { return 0; } const holder = document.createElement("div"); holder.append(r.cloneContents()); return say(onPage(holder)).length; }
function spanOf(r) { // [[paragraph, place], [paragraph, place]], or null when it isn't in text that can be changed
  const a = paraOf(r.startContainer), b = paraOf(r.endContainer), list = paras();
  if (a && b) return [[a, offset(a, r.startContainer, r.startOffset)], [b, offset(b, r.endContainer, r.endOffset)]];
  const inside = list.filter((p) => r.intersectsNode(p)); // from Ctrl+A, for example
  if (!inside.length) return null;
  const last = inside[inside.length - 1];
  return [a ? [a, offset(a, r.startContainer, r.startOffset)] : [inside[0], 0], b ? [b, offset(b, r.endContainer, r.endOffset)] : [last, say(onPage(last)).length]];
}
function range(s) { const r = document.createRange(); r.setStart(s.startContainer, s.startOffset); r.setEnd(s.endContainer, s.endOffset); return r; }

const free = (x) => { const next = (n) => { let c = n.nextElementSibling; while (c && ["bookmarkStart", "bookmarkEnd", "proofErr"].some((t) => tag(c, t))) c = c.nextElementSibling; return c; }; return next(x); };
function joined(list) { return list.every((p, i) => !i || free(xOf.get(list[i - 1])) === xOf.get(p) && list[i - 1].parentNode === p.parentNode); }
const inline = (n) => { const out = []; const walk = (x) => { for (const c of x.children) if (tag(c, "r")) out.push(...[...c.children].filter((t) => !tag(t, "rPr"))); else if (THROUGH.some((name) => tag(c, name))) { if (inside(c)) walk(inside(c)); } else if (!tag(c, "pPr") && !tag(c, "sdtPr") && !tag(c, "sdtEndPr")) out.push(c); }; walk(n); return out; }; // every piece of a paragraph, in order
function prune(x) { // what has nothing in it any more
  for (const n of [...x.getElementsByTagName("*")].reverse()) if (n.parentNode && (tag(n, "r") && ![...n.children].some((c) => !tag(c, "rPr")) || THROUGH.some((name) => tag(n, name) && name !== "sdtContent") && inside(n) && !inside(n).children.length)) n.remove();
}
function split(p, at) { // gives the second half. Each piece goes to one of the two
  const x = xOf.get(p), items = inFile(x), length = say(items).length, x2 = x.cloneNode(true), p2 = p.cloneNode(false), props = kid(x, "pPr"), section = kid(props, "sectPr");
  for (const a of [...x2.attributes]) if (/paraId|textId/.test(a.name)) x2.removeAttributeNode(a);
  section?.remove(); // the end of a section stays at the last of the two
  const mine = inline(x), theirs = inline(x2), known = new Map(items.map((i) => [i.node, i]));
  let from = 0, look = null;
  mine.forEach((n, k) => {
    const i = known.get(n), size = i?.text.length || 0, second = from > at || (size ? from >= at : from === at && i?.mark === "begin" && at < length);
    if (i?.kind === "text" && from <= at) look = i;
    if (i?.kind === "text" && from < at && from + size > at) { n.textContent = i.text.slice(0, at - from); theirs[k].textContent = i.text.slice(at - from); for (const t of [n, theirs[k]]) t.setAttributeNS("http://www.w3.org/XML/1998/namespace", "xml:space", "preserve"); }
    else if (second) n.remove();
    else theirs[k].remove();
    from += size;
  });
  prune(x); prune(x2);
  if (look && !look.fixed && !say(inFile(x2))) { // what you type goes on looking the same, but not as a link
    const r = xml.createElementNS(W, "w:r"), as = kid(look.run, "rPr");
    if (as && !tag(look.run.parentNode, "hyperlink")) r.append(as.cloneNode(true));
    r.append(xml.createElementNS(W, "w:t")); x2.append(r);
  }
  x.after(x2);
  xOf.set(p2, x2);
  p2.classList.remove("fresh");
  const r = document.createRange();
  for (const n of p.querySelectorAll("[data-fill]")) n.remove();
  let spot = [p, p.childNodes.length], seenTo = 0;
  for (const i of onPage(p)) {
    if (i.kind === "text" && seenTo <= at && seenTo + i.text.length >= at) { spot = [i.node, at - seenTo]; if (seenTo + i.text.length > at || seenTo < at) break; }
    else if (seenTo === at) { spot = [i.node.parentNode, [...i.node.parentNode.childNodes].indexOf(i.node)]; break; }
    seenTo += i.text.length;
  }
  r.setStart(...spot); r.setEnd(p, p.childNodes.length);
  p2.append(r.extractContents());
  p.after(p2);
  if (at === length) { // after a heading comes text
    const id = attr(kid(props, "pStyle"), "val"), style = id && [...(styles?.getElementsByTagNameNS(W, "style") || [])].find((s) => attr(s, "styleId") === id), next = attr(kid(style, "next"), "val");
    if (next && next !== id) {
      const own = kid(x2, "pPr"), like = [...page.querySelectorAll("p")].find((q) => q.classList.contains("docx_" + next.toLowerCase()));
      kid(own, "pStyle").setAttributeNS(W, "w:val", next); kid(own, "rPr")?.remove(); for (const n of x2.getElementsByTagNameNS(W, "rPr")) if (tag(n.parentNode, "r")) { n.remove(); break; }
      p2.className = like?.className || "docx_" + next.toLowerCase(); p2.removeAttribute("style"); p2.replaceChildren();
    }
    for (const a of p2.querySelectorAll("a")) a.replaceWith(...a.childNodes);
  }
  fill(p); fill(p2);
  return p2;
}
function drop(p, into) { // into: the paragraph that keeps the ends of fields that began or end elsewhere
  const x = xOf.get(p), marks = inFile(x).filter((i) => i.mark && ["begin", "separate", "end", "instrText"].includes(i.mark)), open = marks.reduce((n, i) => n + (i.mark === "begin" ? 1 : i.mark === "end" ? -1 : 0), 0);
  if (into && (open || marks[0]?.mark !== "begin" && marks.length)) for (const i of marks) { const r = i.run.cloneNode(false); r.append(i.node); xOf.get(into).append(r); }
  x.remove(); p.remove();
}
function merge(p, q) { // q's text comes after p's
  const x = xOf.get(p), y = xOf.get(q), empty = !say(onPage(p)), last = kid(kid(y, "pPr"), "sectPr"), look = kid(y, "pPr")?.cloneNode(true);
  if (empty) { // it's as if the empty one was never there
    for (const n of inFile(x)) if (n.kind === "text" && !n.fixed) n.node.remove();
    prune(x);
    kid(x, "pPr")?.remove();
    if (look) x.prepend(look);
    p.className = q.className; q.getAttribute("style") ? p.setAttribute("style", q.getAttribute("style")) : p.removeAttribute("style");
    p.replaceChildren();
  } else if (last) { let props = kid(x, "pPr"); if (!props) { props = xml.createElementNS(W, "w:pPr"); x.prepend(props); } props.append(last.cloneNode(true)); }
  for (const n of p.querySelectorAll("[data-fill]")) n.remove();
  x.append(...[...y.children].filter((n) => !tag(n, "pPr")));
  p.append(...q.childNodes);
  y.remove(); q.remove();
  fill(p);
}
function change([[p, a], [q, b]], texts, soon = false) { // what is between these two places becomes these paragraphs
  shut(soon && p === q ? p : null);
  const list = paras();
  const i = list.indexOf(p), j = list.indexOf(q), within = list.slice(i, j + 1), op = open || { at: i, before: within.map(keep), time: performance.now(), p }, whole = joined(within);
  let end = [p, a + texts[0].length];
  if (p === q) {
    if (texts.length === 1) { putFile(xOf.get(p), a, b, texts[0]); putPage(p, a, b, texts[0]); }
    else { putFile(xOf.get(p), a, b, ""); putPage(p, a, b, ""); let last = split(p, a); if (texts[texts.length - 1]) { putFile(xOf.get(last), 0, 0, texts[texts.length - 1]); putPage(last, 0, 0, texts[texts.length - 1]); } middle(p, a, texts); end = [last, texts[texts.length - 1].length]; }
  } else {
    const length = say(onPage(p)).length;
    putFile(xOf.get(p), a, length, ""); putPage(p, a, length, "");
    putFile(xOf.get(q), 0, b, ""); putPage(q, 0, b, "");
    for (const n of within.slice(1, -1)) { if (whole) drop(n, p); else { const l = say(onPage(n)).length; putFile(xOf.get(n), 0, l, ""); putPage(n, 0, l, ""); } }
    if (whole) merge(p, q);
    if (texts.length === 1) { putFile(xOf.get(p), a, a, texts[0]); putPage(p, a, a, texts[0]); }
    else { const last = split(p, a); if (texts[texts.length - 1]) { putFile(xOf.get(last), 0, 0, texts[texts.length - 1]); putPage(last, 0, 0, texts[texts.length - 1]); } middle(p, a, texts); end = [last, texts[texts.length - 1].length]; }
  }
  op.count = (op.count ?? within.length) + paras().length - list.length;
  open = op;
  if (!soon) shut();
  place(...end);
  redo = [];
  touched();
}
function middle(p, a, texts) { // pasted paragraphs between the two halves look like the first
  if (texts[0]) { putFile(xOf.get(p), a, a, texts[0]); putPage(p, a, a, texts[0]); }
  let last = p;
  for (const t of texts.slice(1, -1)) {
    const n = split(last, say(onPage(last)).length);
    if (t) { putFile(xOf.get(n), 0, 0, t); putPage(n, 0, 0, t); }
    last = n;
  }
}
function shut(p) { // the step that was going on is over, unless you go on typing in the same place
  if (!open || p && open.p === p && open.count === 1 && performance.now() - open.time < 1500) { if (open) open.time = performance.now(); return; }
  const list = paras();
  undo.push({ at: open.at, before: open.before, after: list.slice(open.at, open.at + open.count).map(keep) });
  if (undo.length > 300) undo.shift();
  open = null;
}
function step(from, to, name) {
  shut();
  const op = from.pop();
  if (!op) return;
  to.push(op);
  const other = name === "before" ? "after" : "before", list = paras(), now = list.slice(op.at, op.at + op[other].length), fresh = op[name].map(wake);
  now.forEach((n, i) => { if (fresh[i]) { xOf.get(n).replaceWith(xOf.get(fresh[i])); n.replaceWith(fresh[i]); } else drop(n); });
  for (let i = now.length; i < fresh.length; i++) { xOf.get(fresh[i - 1]).after(xOf.get(fresh[i])); fresh[i - 1].after(fresh[i]); }
  const last = fresh[fresh.length - 1];
  place(last, say(onPage(last)).length);
  last.scrollIntoView({ block: "nearest" });
  touched();
}
function touched() { dirty = true; parent.postMessage({ event: "changed" }, "*"); }

// ---------------------------------------------------------------- what you type

let composing = null;
addEventListener("compositionstart", () => { const p = paraOf(getSelection().anchorNode); if (!p) return; shut(p); composing = { p, op: open || { at: paras().indexOf(p), before: [keep(p)], count: 1, time: performance.now(), p } }; });
addEventListener("compositionend", () => {
  const c = composing;
  composing = null;
  if (!c || !c.p.isConnected) return;
  const s = getSelection(), at = paraOf(s.anchorNode) === c.p ? offset(c.p, s.anchorNode, s.anchorOffset) : null, was = say(inFile(xOf.get(c.p))), now = say(onPage(c.p));
  let a = 0, b = 0;
  while (a < was.length && a < now.length && was[a] === now[a]) a++;
  while (b < was.length - a && b < now.length - a && was[was.length - 1 - b] === now[now.length - 1 - b]) b++;
  if (was === now) return;
  putFile(xOf.get(c.p), a, was.length - b, now.slice(a, now.length - b));
  fill(c.p);
  if (at !== null) place(c.p, at);
  open = c.op;
  redo = [];
  touched();
});
addEventListener("beforeinput", (e) => {
  if (!editing || composing && e.inputType === "insertCompositionText") return;
  e.preventDefault();
  if (e.inputType === "historyUndo") return step(undo, redo, "before");
  if (e.inputType === "historyRedo") return step(redo, undo, "after");
  const s = getSelection(), given = e.getTargetRanges()[0], r = given ? range(given) : s.rangeCount ? s.getRangeAt(0) : null, now = r && spanOf(r);
  if (!now) return;
  if (!s.isCollapsed && now[0][0] !== now[1][0] && now[1][1] === 0) { const list = paras(), end = list[list.indexOf(now[1][0]) - 1]; if (end) now[1] = [end, say(onPage(end)).length]; } // three clicks select up to the next paragraph, but don't mean that one
  const text = (e.data ?? e.dataTransfer?.getData("text/plain") ?? "").replace(/\r\n?/g, "\n").replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\ufffc]/g, "");
  switch (e.inputType) {
    case "insertText": case "insertReplacementText": case "insertCompositionText": return change(now, [text.replace(/\n/g, " ")], !/\s/.test(text) || s.isCollapsed);
    case "insertFromPaste": case "insertFromDrop": case "insertFromYank": return text && change(now, text.replace(/\n$/, "").split(/\n+/));
    case "insertParagraph": return change(now, ["", ""]);
    case "insertLineBreak": return change(now, ["\n"]);
  }
  if (!e.inputType.startsWith("delete")) return;
  const [[p, a], [q, b]] = now;
  if (p === q && a === b) { // at an edge: the next paragraph comes here, or this one goes to the one before
    const list = paras(), i = list.indexOf(p), other = e.inputType.includes("Forward") ? a === say(onPage(p)).length && list[i + 1] : a === 0 && list[i - 1];
    if (!other) return;
    const pair = e.inputType.includes("Forward") ? [p, other] : [other, p];
    if (!joined(pair)) return;
    return change([[pair[0], say(onPage(pair[0])).length], [pair[1], 0]], [""]);
  }
  change(now, [""], p === q && b - a === 1);
});
addEventListener("keydown", (e) => {
  if (!editing || !(e.ctrlKey || e.metaKey) || e.altKey) { if (editing && e.key === "Tab") { e.preventDefault(); const r = getSelection().rangeCount && spanOf(getSelection().getRangeAt(0)); if (r && !e.shiftKey) change(r, ["\t"]); } return; }
  const k = e.key.toLowerCase();
  if (k === "z") { e.preventDefault(); e.shiftKey ? step(redo, undo, "after") : step(undo, redo, "before"); }
  else if (k === "y") { e.preventDefault(); step(redo, undo, "after"); }
  else if ("biu".includes(k)) e.preventDefault(); // only the text can be changed here
});
addEventListener("click", (e) => {
  const a = e.target.closest?.("a[href]");
  if (!a) return;
  e.preventDefault();
  const to = a.getAttribute("href");
  if (editing && !e.ctrlKey && !e.metaKey) return;
  if (to.includes("#") && !/^https?:/i.test(to)) document.getElementById(to.split("#").pop())?.scrollIntoView();
  else if (/^https?:/i.test(to)) parent.postMessage({ event: "open", href: to }, "*");
});

// ---------------------------------------------------------------- opening and saving

const made = docx.defaultOptions.h;
function h(e) { // the renderer's own way to make elements, but marking what isn't plain text
  const n = made(e), c = e?.children;
  if (n.nodeType !== 1 || typeof e !== "object" || e instanceof Node) return n;
  const only = Array.isArray(c) && c.length === 1 && typeof c[0] === "string" ? c[0] : null;
  if (e.tagName === "span" && only === "\u2003") n.dataset.tab = "1";
  else if (only !== null && (e.tagName === "sup" || e.tagName === "span" && e.style?.fontFamily)) n.dataset.atom = "1";
  else if (e.tagName === "div" && n.style?.display === "inline-block" || ["img", "svg", "math", "object"].includes(e.tagName)) n.dataset.atom = "1";
  return n;
}
async function openFile(data) {
  zip = await JSZip.loadAsync(data, { createFolders: false });
  const read = async (path) => { const f = zip.file(path); if (!f) return null; const d = new DOMParser().parseFromString(await f.async("string"), "application/xml"); if (d.querySelector("parsererror")) throw new Error("A part of this file is damaged: " + path); return d; };
  const rels = await read("_rels/.rels");
  main = [...(rels?.documentElement.children || [])].find((r) => r.getAttribute("Type")?.endsWith("/officeDocument"))?.getAttribute("Target")?.replace(/^\//, "") || "word/document.xml";
  xml = await read(main);
  if (!xml) throw new Error("This isn't a Word file that can be read.");
  styles = await read(main.replace(/[^/]+$/, "styles.xml"));
}
async function counting(z, doc) { // the renderer counts every list by itself. In Word, those with the same pattern go on counting, unless they say where to start
  const path = main.replace(/[^/]+$/, "numbering.xml"), f = z.file(path);
  if (!f) return;
  const x = new DOMParser().parseFromString(await f.async("string"), "application/xml"), root = x.documentElement, abstracts = new Map([...root.children].filter((n) => tag(n, "abstractNum")).map((n) => [attr(n, "abstractNumId"), n])), first = new Map(), to = new Map();
  let id = 90000;
  for (const n of [...root.children].filter((n) => tag(n, "num"))) {
    const of = kid(n, "abstractNumId"), starts = [...n.children].filter((c) => tag(c, "lvlOverride") && kid(c, "startOverride")), pattern = abstracts.get(attr(of, "val"));
    if (starts.length && pattern) {
      const own = pattern.cloneNode(true);
      own.setAttributeNS(W, "w:abstractNumId", ++id);
      for (const s of starts) { const level = [...own.children].find((l) => tag(l, "lvl") && attr(l, "ilvl") === attr(s, "ilvl")), start = level && kid(level, "start"); start?.setAttributeNS(W, "w:val", attr(kid(s, "startOverride"), "val")); }
      root.insertBefore(own, [...root.children].find((c) => tag(c, "num")));
      of.setAttributeNS(W, "w:val", id);
    } else if (![...n.children].some((c) => tag(c, "lvlOverride"))) { const key = attr(of, "val"); if (first.has(key)) to.set(attr(n, "numId"), first.get(key)); else first.set(key, attr(n, "numId")); }
  }
  for (const n of doc.getElementsByTagNameNS(W, "numId")) if (to.has(attr(n, "val"))) n.setAttributeNS(W, "w:val", to.get(attr(n, "val")));
  z.file(path, new XMLSerializer().serializeToString(x), { createFolders: false });
}
async function draw() { // the document as it is in xml now
  const copy = xml.cloneNode(true);
  for (const name of ["sdt", "fldSimple", "moveTo", "bdo", "dir", "customXml"]) for (const n of [...copy.getElementsByTagNameNS(W, name)].reverse()) n.replaceWith(...[...(inside(n)?.children || [])].filter((c) => !/Pr$/.test(c.localName))); // the renderer leaves out what is in these
  for (const n of [...copy.getElementsByTagNameNS(W, "noBreakHyphen")]) { const t = copy.createElementNS(W, "w:t"); t.textContent = "\u2011"; n.replaceWith(t); }
  for (const name of ["footnoteReference", "endnoteReference"]) for (const n of copy.getElementsByTagNameNS(W, name)) kid(kid(n.parentNode, "rPr"), "vertAlign")?.remove(); // it draws such a piece twice, and counts it twice. Its number is raised anyway
  all(copy).forEach((p, i) => { const mark = copy.createElementNS(W, "w:bookmarkStart"); mark.setAttributeNS(W, "w:id", 900000 + i); mark.setAttributeNS(W, "w:name", "qubane-" + i); const props = kid(p, "pPr"); props ? props.after(mark) : p.prepend(mark); });
  const temporary = Object.assign(zip.clone(), { files: Object.assign(Object.create(null), zip.files) }); // clone() shares the list of files, so what is only for drawing would be saved too
  temporary.file(main, new XMLSerializer().serializeToString(copy), { createFolders: false });
  await counting(temporary, copy);
  temporary.file(main, new XMLSerializer().serializeToString(copy), { createFolders: false });
  const fresh = document.createElement("div"), looks = document.createElement("div");
  fresh.id = "paper";
  await docx.renderAsync(await temporary.generateAsync({ type: "arraybuffer" }), fresh, looks, { h, useBase64URL: true, renderAltChunks: false, breakPages: true, className: "docx" });
  for (const s of looks.querySelectorAll("style")) s.textContent = s.textContent.replace(/[\uf0b7\uf0a7\uf0d8\uf0fc\uf076\uf0a8]/g, (c) => ({ "\uf0b7": "•", "\uf0a7": "▪", "\uf0d8": "➢", "\uf0fc": "✓", "\uf076": "❖", "\uf0a8": "□" })[c]); // signs that only one font on Windows has
  const own = all(xml), counts = new Map();
  const marks = [...fresh.querySelectorAll('span[id^="qubane-"]')].map((m) => [m, Number(m.id.slice(7))]);
  for (const [, i] of marks) counts.set(i, (counts.get(i) || 0) + 1);
  for (const [m, i] of marks) {
    const p = m.closest("p");
    m.remove();
    if (!p || !own[i] || counts.get(i) > 1 || p.closest("header, footer") || p.querySelector("p")) continue;
    if (seen(onPage(p)) !== seen(inFile(own[i])) || say(inFile(own[i])).includes("\u0000")) continue;
    p.dataset.p = "1";
    xOf.set(p, own[i]);
    fill(p);
  }
  for (const n of fresh.querySelectorAll("[data-atom], [data-tab]")) n.contentEditable = "false";
  const x = scrollX, y = scrollY;
  document.body.replaceChildren(looks, fresh);
  page = fresh;
  fit();
  scrollTo(x, y);
  setEdit(editing);
}
function fit() { // for a page that's wider than the panel, first its margins get smaller, and then all of it
  if (!page) return;
  const room = innerWidth - 34;
  let scale = 1;
  for (const s of page.querySelectorAll("section.docx")) {
    const own = (s.own ??= (({ width, paddingLeft, paddingRight }) => ({ width: parseFloat(width) || 0, left: parseFloat(paddingLeft) || 0, right: parseFloat(paddingRight) || 0 }))(getComputedStyle(s))), cut = Math.max(0, Math.min(own.width - room, own.left + own.right - 56)), share = own.left / (own.left + own.right || 1);
    s.style.width = own.width - cut + "px";
    s.style.paddingLeft = own.left - cut * share + "px"; s.style.paddingRight = own.right - cut * (1 - share) + "px";
    scale = Math.min(scale, room / (own.width - cut));
  }
  page.style.zoom = Math.max(0.35, scale);
}
addEventListener("resize", fit);
addEventListener("focus", () => parent.postMessage({ event: "focus" }, "*"));
function setEdit(on) {
  editing = on;
  page.classList.toggle("editing", on);
  page.contentEditable = on ? "true" : "inherit";
  page.spellcheck = on;
  for (const n of page.querySelectorAll("header, footer, p:not([data-p])")) if (!n.closest("[data-p]")) { n.contentEditable = on ? "false" : "inherit"; if (on && n.textContent.trim()) n.title = "This part can only be changed in Word"; else n.removeAttribute("title"); }
  if (!on) shut();
}
const texts = (doc) => all(doc).map((p) => say(inFile(p)));
const caret = () => { const s = getSelection(), p = editing && document.hasFocus() && paraOf(s.anchorNode); return p ? [paras().indexOf(p), say(onPage(p)), offset(p, s.anchorNode, s.anchorOffset)] : null; };
function back(c) { if (!c) return; const list = paras(), p = list.find((q, i) => i >= c[0] && say(onPage(q)) === c[1]) || list.find((q) => say(onPage(q)) === c[1]) || list[Math.min(c[0], list.length - 1)]; if (p) { page.focus({ preventScroll: true }); place(p, Math.min(c[2], say(onPage(p)).length)); } }
function flash(old) { // what wasn't there before
  const have = new Set(old);
  for (const p of page.querySelectorAll("p[data-p]")) if (!have.has(say(onPage(p))) && say(onPage(p)).trim()) { p.classList.add("fresh"); setTimeout(() => p.classList.remove("fresh"), 2500); }
}

const does = {
  async open({ data, again }) {
    const old = again && xml ? texts(xml) : null, c = old && caret();
    await openFile(data);
    undo = []; redo = []; open = null; dirty = false;
    await draw();
    base = texts(xml);
    if (old) { flash(old); back(c); }
  },
  edit({ on }) {
    setEdit(on);
    if (on && paras().length) { const s = paras().find((p) => p.getBoundingClientRect().bottom > 0); page.focus({ preventScroll: true }); if (s) place(s, 0); }
  },
  async collect() {
    if (!dirty) return null;
    dirty = false;
    zip.file(main, '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + new XMLSerializer().serializeToString(xml.documentElement), { createFolders: false });
    return { data: await zip.generateAsync({ type: "arraybuffer", compression: "DEFLATE" }), base: texts(xml) };
  },
  saved({ base: b }) { base = b; },
  failed() { dirty = true; },
  async compare({ data }) { // Claude changed the file too: what you had, what you made of it, and what Claude did
    const mine = xml, list = texts(xml);
    does.waiting = { mine, c: caret(), before: list };
    shut();
    await openFile(data);
    return { base, mine: list, theirs: texts(xml) };
  },
  async rebase({ parts }) { // parts: [from, to) of Claude's paragraphs that become [from, to) of yours
    const { mine, c, before } = does.waiting, yours = all(mine), theirs = all(xml);
    base = texts(xml);
    for (const [k0, k1, j0, j1] of [...parts].reverse()) {
      let last = theirs[k0 - 1] || null;
      for (let n = 0; n < Math.max(k1 - k0, j1 - j0); n++) {
        const t = k0 + n < k1 ? theirs[k0 + n] : null, m = j0 + n < j1 ? yours[j0 + n] : null, r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships";
        if (!m) { const cell = t.parentNode; if (tag(cell, "tc") && [...cell.children].filter((q) => tag(q, "p")).length < 2) putFile(t, 0, say(inFile(t)).length, ""); else t.remove(); continue; }
        const same = n > 0 || j0 > 0 ? yours[j0 + n - 1]?.parentNode === m.parentNode : true, plain = ![...m.getElementsByTagName("*")].some((q) => tag(q, "sectPr") || tag(q, "p") || [...q.attributes].some((a) => a.namespaceURI === r)); // else it points to other parts of your version
        let put;
        if (t && !plain) { // only what you typed, so that its pictures and links stay
          const was = say(inFile(t)), now = say(inFile(m));
          let a = 0, b = 0;
          while (a < was.length && a < now.length && was[a] === now[a]) a++;
          while (b < was.length - a && b < now.length - a && was[was.length - 1 - b] === now[now.length - 1 - b]) b++;
          if (was !== now) putFile(t, a, was.length - b, now.slice(a, now.length - b).replaceAll(ATOM, ""));
          put = t;
        }
        else {
          put = xml.importNode(m, true);
          if (!plain) for (const q of [...put.getElementsByTagName("*")]) if (tag(q, "sectPr") || tag(q, "drawing") || tag(q, "object") || tag(q, "pict")) q.remove(); else for (const a of [...q.attributes]) if (a.namespaceURI === r) q.removeAttributeNode(a);
          if (t) t.replaceWith(put); else if (last && (same || !theirs[k1])) last.after(put); else if (theirs[k1]) theirs[k1].before(put); else kid(xml.documentElement, "body").prepend(put);
        }
        last = put;
      }
    }
    undo = []; redo = []; open = null; dirty = true;
    await draw();
    flash(before);
    back(c);
  },
};
let last = Promise.resolve();
addEventListener("message", (e) => {
  if (e.source !== parent) return;
  const { id, name, dark, ...given } = e.data;
  if (dark !== undefined) document.documentElement.style.colorScheme = dark ? "dark" : "light";
  last = last.then(() => does[name](given)).then((result) => parent.postMessage({ id, result: result ?? null }, "*"), (x) => parent.postMessage({ id, error: String(x?.message || x).slice(0, 300) }, "*"));
});
parent.postMessage({ ready: true }, "*");
