// Markdown to page elements. Text only ever becomes text: no HTML from the model, a website or a file can get in,
// links go to http(s) only, and images aren't loaded (one could reach into your home network).

export function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (value === false || value === null || value === undefined) continue;
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (name === "class") node.className = value;
    else if (["value", "checked", "disabled", "hidden", "open", "selected"].includes(name)) node[name] = value;
    else node.setAttribute(name, value === true ? "" : value);
  }
  node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

export function link(address, ...children) {
  let url;
  try { url = new URL(address); } catch { url = null; }
  if (!url || !["http:", "https:"].includes(url.protocol)) return el("span", {}, ...children);
  return el("a", { href: url.href, target: "_blank", rel: "noopener noreferrer", title: url.href }, ...children);
}

export const rich = { math: null, colors: null, block: null }; // set by the page: how formulas, colors and special code blocks are drawn
// While a text is edited, formulas and pictures stay the text they're written as (data-src), and what looks different from
// how it's written remembers that (data-raw): \* for a star, or a line that goes on.
let editing = false;
const source = (text) => el("span", { "data-src": "" }, text), soft = (text) => text.split(/(\n[ \t]*)/).filter(Boolean).map((t) => (t[0] === "\n" ? el("span", { "data-raw": t }, " ") : t));
function formula(tex, display) {
  const node = el("span", { class: display ? "math display" : "math" }, tex);
  rich.math?.(node, tex, display);
  return node;
}

const INLINE = new RegExp([
  /\\\((?<math1>[^\n]{1,1500}?)\\\)/, /\$\$(?<math2>[^$]{1,3000})\$\$/, /\\\[(?<math3>[^\]\n]{1,1500}?)\\\]/, /(?<![\\$\w])\$(?<math4>(?=[^\s$])[^$\n]{0,600}[^\s$\\])\$(?![\w$])/,
  /(?<!`)(?<tick>`+)(?!`)(?<code>[^]{0,20000}?[^`])\k<tick>(?!`)/, /!\[(?<alt>[^\[\]\n]{0,400})\]\((?<src>[^\s()]{1,2000})(?:\s[^)\n]{0,400})?\)/,
  /\[(?<text>(?:[^\[\]\n]|\[[^\[\]\n]{0,200}\]){1,600})\]\((?<href><[^>\n]{1,2000}>|(?:[^\s()]|\([^\s()]{0,400}\)){1,2000})(?:\s+"[^"\n]{0,400}")?\)/,
  /<?(?<bare>https?:\/\/[^\s<>"'`]+[^\s<>"'`.,;:!?)\]}*_])>?/, /\*\*(?<strong>(?=\S)[^]{0,2000}?\S)\*\*(?!\*)/, /(?<![\w_])__(?<strong2>(?=\S)[^]{0,2000}?\S)__(?![\w_])/,
  /\*(?<em>(?=[^\s*])(?:[^*]|\*\*[^*\n]{1,400}\*\*){0,2000}?(?:[^\s*]|\*\*))\*(?!\*)|\*(?<em1>[^\s*])\*(?!\*)/, /(?<![\w_])_(?<em2>(?=[^\s_])[^_]{0,2000}?[^\s_]|[^\s_])_(?![\w_])/, /~~(?<del>(?=\S)[^]{0,2000}?\S)~~/, /\\(?<plain>[!-\/:-@\[-`{-~])/, /(?<br><br\s*\/?>)/,
].map((r) => r.source).join("|"), "g");

export function inline(text, depth = 0) {
  const out = [];
  let at = 0;
  if (depth > 6) return [text];
  for (const m of text.matchAll(INLINE)) {
    if (m.index > at) out.push(...plainly(text.slice(at, m.index)));
    at = m.index + m[0].length;
    const g = m.groups;
    const inner = (t) => inline(t, depth + 1);
    if (g.br) out.push(editing ? source(m[0]) : el("br"));
    else if (editing && (g.math1 ?? g.math2 ?? g.math3 ?? g.math4 ?? g.src) !== undefined) out.push(source(m[0]));
    else if (g.math1 ?? g.math4) out.push(formula(g.math1 ?? g.math4, false));
    else if (g.math2 ?? g.math3) out.push(formula(g.math2 ?? g.math3, true));
    else if (g.code !== undefined) out.push(el("code", {}, g.code.replace(/^ (.+) $/s, "$1")));
    else if (g.src !== undefined) out.push(link(g.src, "[image: " + (g.alt || g.src) + "]"));
    else if (editing && g.text !== undefined) out.push(el("a", { href: /^(https?:|mailto:)/i.test(g.href) ? g.href : null, "data-href": g.href, "data-bare": g.text === g.href, "data-title": m[0].match(/\s+"[^"\n]*"(?=\)$)/)?.[0] }, ...inner(g.text)));
    else if (editing && g.bare !== undefined) out.push(el("a", { href: g.bare, "data-href": g.bare, "data-bare": true }, g.bare)); // data-bare: what you read is the address
    else if (g.text !== undefined) out.push(link(g.href.replace(/^<|>$/g, ""), ...inner(g.text)));
    else if (g.bare !== undefined) out.push(link(g.bare, g.bare));
    else if (g.strong ?? g.strong2) out.push(el("strong", {}, ...inner(g.strong ?? g.strong2)));
    else if (g.em ?? g.em1 ?? g.em2) out.push(el("em", {}, ...inner(g.em ?? g.em1 ?? g.em2)));
    else if (g.del !== undefined) out.push(el("del", {}, ...inner(g.del)));
    else if (g.plain !== undefined) out.push(editing ? el("span", { "data-raw": m[0] }, g.plain) : g.plain);
  }
  if (at < text.length) out.push(...plainly(text.slice(at)));
  return out;
}
const plainly = (text) => (editing ? soft(text) : [text]);

function lines(text) {  // a paragraph's lines, keeping the line breaks the model wrote on purpose
  return text.split(/(?: {2,}|\\)\n/).flatMap((part, i) => (i ? [el("br")] : []).concat(inline(part)));
}

const LIST = /^(\s*)([-*+]|\d{1,9}[.)])(\s+|$)/;
const cells = (row) => row.trim().replace(/^\||\|$/g, "").split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, "|"));

export function code(text, language = "") {
  const inner = el("code", {}, text), block = el("pre", { tabindex: "0" }, inner);
  rich.colors?.(inner, text, language.toLowerCase());
  const copy = el("button", { class: "copy", type: "button", onclick: async () => {
    await navigator.clipboard.writeText(text);
    copy.textContent = "Copied";
    setTimeout(() => { copy.textContent = "Copy"; }, 1500);
  } }, "Copy");
  return el("div", { class: "codeblock" }, language && el("span", { class: "language" }, language), copy, rich.block?.(text, language.toLowerCase()), block);
}

// marks: gets the lines [from, to) that each block was written in.
export function blocks(text, depth = 0, marks = null) {
  const rows = text.replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  let i = 0, from = 0;
  const starts = (row) => /^\s{0,3}(#{1,6}\s|```|~~~|>|([-*_])(\s*\2){2,}\s*$)/.test(row) || LIST.test(row);
  while (i < rows.length) {
    const row = rows[i];
    if (marks) { if (marks.length < out.length) marks.push([from, i]); from = i; }
    if (!row.trim()) { i++; continue; }
    let m = row.match(/^(\s{0,3})(`{3,}|~{3,})\s*([^`]*)$/);
    if (m) {
      const body = [];
      const end = new RegExp("^\\s{0,3}" + m[2][0] + "{" + m[2].length + ",}\\s*$");
      for (i++; i < rows.length && !end.test(rows[i]); i++) body.push(rows[i].startsWith(m[1]) ? rows[i].slice(m[1].length) : rows[i].trimStart());
      const closed = i < rows.length;
      i++;
      const language = editing ? m[3].trim() : m[3].trim().split(/\s/)[0];
      out.push(language === "math" && closed && !editing ? formula(body.join("\n"), true) : rich.diagram && closed && rich.diagram(body.join("\n"), language.toLowerCase()) || code(body.join("\n"), language));
      continue;
    }
    if ((m = row.match(/^\s{0,3}(\$\$|\\\[)(.*)$/))) { // a formula of its own, over one or more lines
      const end = m[1] === "$$" ? "$$" : "\\]", body = [];
      let rest = m[2], j = i;
      while (j < rows.length && j - i < 200 && !rest.trimEnd().endsWith(end)) { body.push(rest); rest = rows[++j] ?? ""; }
      if (j < rows.length && rest.trimEnd().endsWith(end)) {
        body.push(rest.trimEnd().slice(0, -2));
        const tex = body.join("\n").trim();
        if (tex && !tex.includes(end)) { out.push(editing ? el("p", {}, source(rows.slice(i, j + 1).join("\n").trim())) : formula(tex, true)); i = j + 1; continue; }
      }
    }
    if ((m = row.match(/^\s{0,3}(#{1,6})\s+(.*?)(?:\s+#+)?\s*$/))) { out.push(el("h" + m[1].length, {}, ...inline(m[2]))); i++; continue; }
    if (/^\s{0,3}\S/.test(row) && /^=+\s*$/.test(rows[i + 1] || "") && !starts(row)) { out.push(el("h1", {}, ...inline(row.trim()))); i += 2; continue; }
    if (!depth && /^( {4}|\t)/.test(row) && !LIST.test(row)) { // code that is only moved to the right
      const body = [];
      for (; i < rows.length && (/^( {4}|\t)/.test(rows[i]) || !rows[i].trim()); i++) body.push(rows[i].replace(/^( {4}|\t)/, ""));
      while (!body[body.length - 1].trim()) { body.pop(); i--; }
      out.push(code(body.join("\n")));
      continue;
    }
    if (/^\s{0,3}([-*_])(\s*\1){2,}\s*$/.test(row)) { out.push(el("hr")); i++; continue; }
    if (/^\s{0,3}>/.test(row) && depth < 8) {
      const body = [];
      for (; i < rows.length && rows[i].trim() && (/^\s{0,3}>/.test(rows[i]) || !starts(rows[i])); i++) body.push(rows[i].replace(/^\s{0,3}> ?/, ""));
      out.push(el("blockquote", {}, ...blocks(body.join("\n"), depth + 1)));
      continue;
    }
    if (row.includes("|") && i + 1 < rows.length && /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/.test(rows[i + 1]) && rows[i + 1].includes("-") && cells(row).length === cells(rows[i + 1]).length) {
      const align = cells(rows[i + 1]).map((c) => (/^:-+:$/.test(c) ? "center" : /-:$/.test(c) ? "right" : null));
      const line = (r, tag) => { const all = cells(r); return el("tr", {}, ...(editing && all.length > align.length ? all : align).map((_, n) => el(tag, { class: align[n] && "to-" + align[n] }, ...inline(all[n] ?? "")))); };
      const head = line(row, "th");
      const body = [];
      for (i += 2; i < rows.length && rows[i].includes("|") && rows[i].trim(); i++) body.push(line(rows[i], "td"));
      out.push(el("div", { class: "table" }, el("table", {}, el("thead", {}, head), el("tbody", {}, ...body))));
      continue;
    }
    if ((m = row.match(LIST)) && depth < 12) {
      const numbered = /\d/.test(m[2]);
      const list = el(numbered ? "ol" : "ul", { start: numbered && parseInt(m[2], 10) !== 1 ? parseInt(m[2], 10) : null });
      const margin = m[1].length;
      while (i < rows.length) {
        const item = rows[i].match(LIST);
        if (!item || item[1].length < margin || item[1].length > margin + 1 && list.children.length === 0 || /\d/.test(item[2]) !== numbered) break;
        const inset = item[0].length > item[1].length + item[2].length + 4 ? item[1].length + item[2].length + 1 : item[0].length;
        const body = [rows[i].slice(inset)];
        let loose = false;
        for (i++; i < rows.length; i++) {
          const r = rows[i];
          const lead = r.length - r.trimStart().length;
          if (!r.trim()) { if (i + 1 < rows.length && rows[i + 1].trim() && rows[i + 1].length - rows[i + 1].trimStart().length > margin + 1) { body.push(""); loose = true; continue; } break; }
          if (LIST.test(r) && lead <= margin + 1) break;
          if (lead <= margin && (loose || starts(r))) break;
          body.push(lead >= inset ? r.slice(inset) : r.trimStart());
        }
        const task = body[0].match(/^\[([ xX])\]\s+/);
        if (task) body[0] = body[0].slice(task[0].length);
        const inner = blocks(body.join("\n"), depth + 1);
        const first = inner[0]?.tagName === "P" && !loose ? [...inner.shift().childNodes] : [];
        list.append(el("li", { class: task && "task" }, task && el("input", { type: "checkbox", checked: task[1] !== " ", disabled: true }), ...first, ...inner));
        while (i < rows.length && !rows[i].trim() && i + 1 < rows.length && LIST.test(rows[i + 1]) && rows[i + 1].match(LIST)[1].length <= margin + 1 && rows[i + 1].match(LIST)[1].length >= margin) i++;
      }
      if (list.children.length) { out.push(list); continue; }
    }
    const body = [row];
    for (i++; i < rows.length && rows[i].trim() && !starts(rows[i]); i++) body.push(rows[i]);
    out.push(el("p", {}, ...lines(body.join("\n"))));
  }
  if (marks && marks.length < out.length) marks.push([from, i]);
  return out;
}
// The blocks of a text that is to be edited: plain elements without buttons or drawings, each with its lines.
// formulas: whether those get elements of their own, with the formula's text in them.
export function plain(text, make = (n) => n, formulas = false) {
  const { math, colors, block, diagram } = rich, marks = [];
  Object.assign(rich, { math: null, colors: null, block: null, diagram: null });
  editing = !formulas;
  try {
    const nodes = blocks(text, 0, marks);
    return nodes.map((n, i) => [make(n), ...marks[i]]);
  } finally { editing = false; Object.assign(rich, { math, colors, block, diagram }); }
}

export const markdown = (text) => el("div", { class: "md" }, ...blocks(text));
