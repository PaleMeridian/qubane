// Makes a Word file of a Markdown text: headings, lists, tables, code, links, formulas and diagrams as Word knows them.
import { plain } from "/md.js";
import { mathml } from "/rich.js";
import { Zip } from "/zip.js";

const esc = (t) => String(t).replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/g, "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math" xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"';
const HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n';

// ---------------------------------------------------------------- formulas: from KaTeX's MathML to Word's own

const BIG = "∑∏∐∫∬∭∮∯⋃⋂⋁⋀⨁⨂⨀⨄⨆", OVER = { "^": "\u0302", "ˆ": "\u0302", "~": "\u0303", "˜": "\u0303", "¯": "\u0305", "ˉ": "\u0304", "→": "\u20d7", "⃗": "\u20d7", "˙": "\u0307", "¨": "\u0308", "ˇ": "\u030c", "˘": "\u0306", "´": "\u0301", "`": "\u0300" };
const SCRIPT = { "double-struck": "double-struck", script: "script", fraktur: "fraktur", "sans-serif": "sans-serif", monospace: "monospace" };
const wrap = (name, inside) => "<m:" + name + ">" + inside + "</m:" + name + ">", value = (name, v) => '<m:' + name + ' m:val="' + esc(v) + '"/>';
const letters = (t, props = "") => (t ? "<m:r>" + (props && "<m:rPr>" + props + "</m:rPr>") + '<w:rPr><w:rFonts w:ascii="Cambria Math" w:hAnsi="Cambria Math"/></w:rPr><m:t xml:space="preserve">' + esc(t) + "</m:t></m:r>" : "");
const bare = (n) => { while (n && ["mrow", "mstyle", "mpadded"].includes(n.localName) && n.children.length === 1) n = n.children[0]; return n; };
const big = (n) => { n = bare(n); return n?.localName === "mo" && n.textContent.length === 1 && BIG.includes(n.textContent) ? n.textContent : null; };
function row(nodes) {
  let out = "";
  for (let i = 0; i < nodes.length; i++) {
    const n = nodes[i], c = [...n.children], sign = ["msub", "msup", "msubsup", "munder", "mover", "munderover"].includes(n.localName) && big(c[0]) || n.localName === "mo" && big(n);
    if (!sign) { out += one(n); continue; }
    const low = ["msub", "msubsup", "munder", "munderover"].includes(n.localName) ? c[1] : null, high = ["msup", "mover"].includes(n.localName) ? c[1] : ["msubsup", "munderover"].includes(n.localName) ? c[2] : null, rest = [];
    while (i + 1 < nodes.length && !(nodes[i + 1].localName === "mo" && /^[=<>≤≥≠≈≡→⇒,;.]$/.test(nodes[i + 1].textContent))) rest.push(nodes[++i]);
    out += wrap("nary", wrap("naryPr", value("chr", sign) + value("limLoc", n.localName.startsWith("mu") || n.localName === "mover" ? "undOvr" : "subSup") + (low ? "" : value("subHide", 1)) + (high ? "" : value("supHide", 1))) + wrap("sub", low ? one(low) : "") + wrap("sup", high ? one(high) : "") + wrap("e", row(rest)));
  }
  return out;
}
function one(n) {
  const c = [...n.children], t = n.textContent.replace(/[\u2061-\u2064\u200b]/g, ""), e = (k) => wrap("e", one(c[k]));
  switch (n.localName) {
    case "mi": case "mn": case "mo": case "ms": {
      const look = n.getAttribute("mathvariant") || "", kind = Object.keys(SCRIPT).find((k) => look.includes(k));
      const sty = look.includes("bold") ? (look.includes("italic") ? "bi" : "b") : n.localName === "mi" && (look === "normal" || [...t].length > 1) ? "p" : "";
      return letters(t, (kind ? value("scr", kind) : "") + (sty || kind ? value("sty", sty || "p") : ""));
    }
    case "mtext": return letters(t, "<m:nor/>");
    case "mspace": return parseFloat(n.getAttribute("width")) > 0.1 ? letters(parseFloat(n.getAttribute("width")) >= 1 ? "\u2003" : "\u2009") : "";
    case "mphantom": case "annotation": return "";
    case "semantics": return one(c[0]);
    case "mfrac": return wrap("f", (/^0(\.0+)?(px|em)?$/.test(n.getAttribute("linethickness") || "") ? wrap("fPr", value("type", "noBar")) : "") + wrap("num", one(c[0])) + wrap("den", one(c[1])));
    case "msqrt": return wrap("rad", wrap("radPr", value("degHide", 1)) + "<m:deg/>" + wrap("e", row(c)));
    case "mroot": return wrap("rad", wrap("deg", one(c[1])) + e(0));
    case "msup": return big(c[0]) ? row([n]) : wrap("sSup", e(0) + wrap("sup", one(c[1])));
    case "msub": return big(c[0]) ? row([n]) : wrap("sSub", e(0) + wrap("sub", one(c[1])));
    case "msubsup": return big(c[0]) ? row([n]) : wrap("sSubSup", e(0) + wrap("sub", one(c[1])) + wrap("sup", one(c[2])));
    case "mover": {
      const sign = bare(c[1])?.textContent.trim();
      if (big(c[0])) return row([n]);
      if (/^[¯‾―_]$/.test(sign) || sign === "\u00af") return wrap("bar", wrap("barPr", value("pos", "top")) + e(0));
      if (sign === "⏞") return wrap("groupChr", wrap("groupChrPr", value("chr", sign) + value("pos", "top") + value("vertJc", "bot")) + e(0));
      return OVER[sign] ? wrap("acc", wrap("accPr", value("chr", OVER[sign])) + e(0)) : wrap("limUpp", e(0) + wrap("lim", one(c[1])));
    }
    case "munder": {
      const sign = bare(c[1])?.textContent.trim();
      if (big(c[0])) return row([n]);
      if (/^[¯‾―_]$/.test(sign)) return wrap("bar", wrap("barPr", value("pos", "bot")) + e(0));
      return sign === "⏟" ? wrap("groupChr", wrap("groupChrPr", value("chr", sign) + value("pos", "bot") + value("vertJc", "top")) + e(0)) : wrap("limLow", e(0) + wrap("lim", one(c[1])));
    }
    case "munderover": return big(c[0]) ? row([n]) : wrap("limUpp", wrap("e", wrap("limLow", e(0) + wrap("lim", one(c[1])))) + wrap("lim", one(c[2])));
    case "mtable": {
      const rows = c.map((r) => [...r.children]), width = Math.max(1, ...rows.map((r) => r.length)), sides = (n.getAttribute("columnalign") || "center").split(/\s+/);
      return wrap("m", wrap("mPr", wrap("mcs", Array.from({ length: width }, (_, i) => wrap("mc", wrap("mcPr", value("count", 1) + value("mcJc", sides[i] || sides[sides.length - 1])))).join(""))) + rows.map((r) => wrap("mr", Array.from({ length: width }, (_, i) => wrap("e", r[i] ? row([...r[i].children]) : "")).join(""))).join(""));
    }
  }
  const [first, last] = [c[0], c[c.length - 1]], fence = (x) => x?.localName === "mo" && x.getAttribute("fence") === "true";
  if (n.localName === "mrow" && c.length > 1 && fence(first) && fence(last)) return wrap("d", wrap("dPr", value("begChr", first.textContent) + value("endChr", last.textContent)) + wrap("e", row(c.slice(1, -1))));
  return c.length ? row(c) : n.localName === "mrow" || n.localName === "mstyle" ? "" : letters(t);
}

// ---------------------------------------------------------------- the document

class Writer {
  constructor(picture) { Object.assign(this, { picture, links: new Map(), lists: [], pictures: [], names: 0 }); }
  link(address) { if (!this.links.has(address)) this.links.set(address, "rIdL" + (this.links.size + 1)); return this.links.get(address); }
  async words(node, look = {}) { // what stands in a line
    let out = "";
    const props = (l) => { const p = (l.link ? '<w:rStyle w:val="Hyperlink"/>' : "") + (l.code ? '<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas" w:cs="Consolas"/>' : "") + (l.bold ? "<w:b/>" : "") + (l.italic ? "<w:i/>" : "") + (l.strike ? "<w:strike/>" : "") + (l.code && !l.link ? '<w:shd w:val="clear" w:color="auto" w:fill="F0F1F3"/>' : ""); return p && "<w:rPr>" + p + "</w:rPr>"; };
    for (const n of node.childNodes) {
      if (n.nodeType === 3) { const t = look.pre ? n.data : n.data.replace(/\s+/g, " "); if (t) out += "<w:r>" + props(look) + t.split("\n").map((l) => '<w:t xml:space="preserve">' + esc(l) + "</w:t>").join("<w:br/>") + "</w:r>"; continue; }
      if (n.nodeType !== 1) continue;
      const tag = n.tagName;
      if (tag === "BR") out += "<w:r><w:br/></w:r>";
      else if (tag === "INPUT") out += "<w:r><w:t xml:space=\"preserve\">" + (n.checked ? "☒ " : "☐ ") + "</w:t></w:r>";
      else if (n.classList.contains("math")) out += await this.formula(n);
      else if (tag === "A" && !look.link) out += '<w:hyperlink r:id="' + this.link(n.href) + '">' + await this.words(n, { ...look, link: true }) + "</w:hyperlink>";
      else out += await this.words(n, { ...look, ...({ STRONG: { bold: true }, B: { bold: true }, EM: { italic: true }, I: { italic: true }, DEL: { strike: true }, S: { strike: true }, CODE: { code: true, pre: true } }[tag] || {}) });
    }
    return out;
  }
  async formula(n) {
    const tex = n.textContent;
    try { return wrap("oMath", one(await mathml(tex, n.classList.contains("display")))); } catch { return "<w:r><w:t xml:space=\"preserve\">" + esc(tex) + "</w:t></w:r>"; }
  }
  para(style, inside, more = "") { return "<w:p>" + (style || more ? "<w:pPr>" + (style ? '<w:pStyle w:val="' + style + '"/>' : "") + more + "</w:pPr>" : "") + inside + "</w:p>"; }
  async block(n, deep = 0, style = "", more = "") {
    const tag = n.tagName;
    if (/^H[1-6]$/.test(tag)) return this.para("Heading" + tag[1], await this.words(n));
    if (n.classList?.contains("math")) return this.para(style, "<m:oMathPara>" + await this.formula(n) + "</m:oMathPara>", more);
    if (tag === "HR") return this.para("", "", '<w:pBdr><w:bottom w:val="single" w:sz="6" w:space="1" w:color="C5CACE"/></w:pBdr>');
    if (n.classList?.contains("codeblock") || tag === "PRE") {
      const text = (n.querySelector("pre code") || n).textContent.replace(/\n$/, ""), kind = { mermaid: "mermaid", dot: "dot", graphviz: "dot" }[n.dataset.language || n.querySelector(".language")?.textContent.toLowerCase()];
      const drawn = kind && await this.picture(kind, text).catch(() => null);
      if (drawn) return this.image(drawn);
      const rows = text.split("\n");
      return rows.map((l) => this.para("Code", '<w:r><w:t xml:space="preserve">' + esc(l) + "</w:t></w:r>", more)).join("") + (deep ? "" : this.para("", "", '<w:spacing w:after="0" w:line="120" w:lineRule="exact"/>'));
    }
    const table = tag === "TABLE" ? n : n.classList?.contains("table") ? n.querySelector("table") : null;
    if (table) return this.table(table, more.match(/w:left="(\d+)"/)?.[1]);
    if (tag === "UL" || tag === "OL") return this.list(n, deep);
    if (tag === "BLOCKQUOTE") { let out = ""; for (const c of n.children) out += await this.block(c, deep, "Quote"); return out; }
    return this.para(style, await this.words(n), more);
  }
  async list(n, deep) {
    const id = this.lists.push({ numbered: n.tagName === "OL", start: Number(n.getAttribute("start")) || 1, deep }), level = Math.min(8, deep);
    let out = "";
    for (const li of n.children) {
      const task = li.classList.contains("task"), line = document.createElement("span"), rest = [];
      for (const c of [...li.childNodes]) (rest.length || c.nodeType === 1 && /^(P|UL|OL|DIV|PRE|BLOCKQUOTE|H[1-6]|HR)$/.test(c.tagName) || c.nodeType === 1 && c.classList.contains("display") ? rest : { push: (x) => line.append(x) }).push(c);
      if (!line.textContent.trim() && !line.children.length && rest[0]?.tagName === "P") line.append(...rest.shift().childNodes);
      const inset = '<w:ind w:left="' + 720 * (level + 1) + '"/>';
      out += this.para("ListParagraph", await this.words(line), task ? '<w:ind w:left="' + (720 * level + 360) + '"/>' : '<w:numPr><w:ilvl w:val="' + level + '"/><w:numId w:val="' + id + '"/></w:numPr>');
      for (const c of rest) if (c.nodeType === 1) out += await this.block(c, deep + 1, "ListParagraph", inset); else if (c.data.trim()) out += this.para("ListParagraph", "<w:r><w:t>" + esc(c.data) + "</w:t></w:r>", inset);
    }
    return out;
  }
  async table(n, inset = 0) {
    const rows = [...n.querySelectorAll("tr")], width = Math.max(1, ...rows.map((r) => r.children.length));
    let out = '<w:tbl><w:tblPr><w:tblStyle w:val="TableGrid"/><w:tblW w:w="' + (inset ? 9000 - inset : 5000) + '" w:type="' + (inset ? "dxa" : "pct") + '"/>' + (inset ? '<w:tblInd w:w="' + inset + '" w:type="dxa"/>' : "") + '<w:tblLook w:val="04A0" w:firstRow="1" w:lastRow="0" w:firstColumn="0" w:lastColumn="0" w:noHBand="0" w:noVBand="1"/></w:tblPr><w:tblGrid>' + ('<w:gridCol w:w="' + Math.floor(9000 / width) + '"/>').repeat(width) + "</w:tblGrid>";
    for (const [i, r] of rows.entries()) {
      out += "<w:tr>" + (i ? "" : "<w:trPr><w:cantSplit/><w:tblHeader/></w:trPr>");
      for (let k = 0; k < width; k++) { const c = r.children[k], side = c?.className.match(/to-(right|center)/)?.[1]; out += "<w:tc><w:tcPr>" + '<w:tcW w:w="' + Math.floor(5000 / width) + '" w:type="pct"/>' + (i ? "" : '<w:shd w:val="clear" w:color="auto" w:fill="F0F1F3"/>') + "</w:tcPr>" + this.para("", c ? await this.words(c, { bold: !i }) : "", '<w:spacing w:before="40" w:after="40" w:line="240" w:lineRule="auto"/>' + (side ? '<w:jc w:val="' + side + '"/>' : "")) + "</w:tc>"; }
      out += "</w:tr>";
    }
    return out + "</w:tbl>" + this.para("", "", '<w:spacing w:after="0" w:line="160" w:lineRule="exact"/>');
  }
  image({ png, width, height }) {
    const n = this.pictures.push(png), fit = Math.min(1, 600 / width, 800 / height), cx = Math.round(width * fit * 9525), cy = Math.round(height * fit * 9525);
    return this.para("", '<w:r><w:drawing><wp:inline distT="0" distB="0" distL="0" distR="0"><wp:extent cx="' + cx + '" cy="' + cy + '"/><wp:docPr id="' + n + '" name="Diagram ' + n + '"/><a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:pic><pic:nvPicPr><pic:cNvPr id="' + n + '" name="Diagram ' + n + '"/><pic:cNvPicPr/></pic:nvPicPr><pic:blipFill><a:blip r:embed="rIdP' + n + '"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill><pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="' + cx + '" cy="' + cy + '"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r>', '<w:jc w:val="center"/>');
  }
  numbering() {
    const signs = ["•", "◦", "▪"], kinds = ["decimal", "lowerLetter", "lowerRoman"];
    const level = (l, i) => '<w:lvl w:ilvl="' + i + '"><w:start w:val="' + (i === Math.min(8, l.deep) ? l.start : 1) + '"/><w:numFmt w:val="' + (l.numbered ? kinds[i % 3] : "bullet") + '"/><w:lvlText w:val="' + (l.numbered ? "%" + (i + 1) + "." : signs[i % 3]) + '"/><w:lvlJc w:val="left"/><w:pPr><w:ind w:left="' + 720 * (i + 1) + '" w:hanging="360"/></w:pPr></w:lvl>';
    return HEAD + "<w:numbering " + NS + ">" + this.lists.map((l, n) => '<w:abstractNum w:abstractNumId="' + n + '"><w:multiLevelType w:val="hybridMultilevel"/>' + Array.from({ length: 9 }, (_, i) => level(l, i)).join("") + "</w:abstractNum>").join("") + this.lists.map((_, n) => '<w:num w:numId="' + (n + 1) + '"><w:abstractNumId w:val="' + n + '"/></w:num>').join("") + "</w:numbering>";
  }
}
const STYLES = (() => {
  const style = (id, name, inside, more = "") => '<w:style w:type="paragraph" w:styleId="' + id + '"' + more + '><w:name w:val="' + name + '"/>' + inside + "</w:style>";
  const heading = (n, size, before) => style("Heading" + n, "heading " + n, '<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:uiPriority w:val="9"/><w:qFormat/><w:pPr><w:keepNext/><w:keepLines/><w:spacing w:before="' + before + '" w:after="100" w:line="240" w:lineRule="auto"/><w:outlineLvl w:val="' + (n - 1) + '"/></w:pPr><w:rPr><w:b/><w:color w:val="1F2A30"/><w:sz w:val="' + size + '"/></w:rPr>');
  return HEAD + "<w:styles " + NS + '><w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="Calibri" w:cs="Calibri"/><w:sz w:val="22"/><w:szCs w:val="22"/><w:lang w:val="' + esc(navigator.language || "en-US") + '"/></w:rPr></w:rPrDefault><w:pPrDefault><w:pPr><w:spacing w:after="160" w:line="264" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>' +
    style("Normal", "Normal", "<w:qFormat/>", ' w:default="1"') + [[36, 360], [28, 300], [24, 240], [22, 200], [22, 200], [22, 200]].map(([s, b], i) => heading(i + 1, s, b)).join("") +
    style("ListParagraph", "List Paragraph", '<w:basedOn w:val="Normal"/><w:qFormat/><w:pPr><w:spacing w:after="60"/></w:pPr>') +
    style("Quote", "Quote", '<w:basedOn w:val="Normal"/><w:qFormat/><w:pPr><w:pBdr><w:left w:val="single" w:sz="18" w:space="10" w:color="C5CACE"/></w:pBdr><w:ind w:left="360"/></w:pPr><w:rPr><w:color w:val="4A565C"/></w:rPr>') +
    style("Code", "Code", '<w:basedOn w:val="Normal"/><w:qFormat/><w:pPr><w:shd w:val="clear" w:color="auto" w:fill="F0F1F3"/><w:spacing w:after="0" w:line="240" w:lineRule="auto"/></w:pPr><w:rPr><w:rFonts w:ascii="Consolas" w:hAnsi="Consolas" w:cs="Consolas"/><w:noProof/><w:sz w:val="19"/></w:rPr>', ' w:customStyle="1"') +
    '<w:style w:type="character" w:styleId="Hyperlink"><w:name w:val="Hyperlink"/><w:rPr><w:color w:val="0563C1"/><w:u w:val="single"/></w:rPr></w:style><w:style w:type="table" w:default="1" w:styleId="TableNormal"><w:name w:val="Normal Table"/><w:tblPr><w:tblInd w:w="0" w:type="dxa"/><w:tblCellMar><w:top w:w="0" w:type="dxa"/><w:left w:w="108" w:type="dxa"/><w:bottom w:w="0" w:type="dxa"/><w:right w:w="108" w:type="dxa"/></w:tblCellMar></w:tblPr></w:style><w:style w:type="table" w:styleId="TableGrid"><w:name w:val="Table Grid"/><w:basedOn w:val="TableNormal"/><w:tblPr><w:tblBorders>' + ["top", "left", "bottom", "right", "insideH", "insideV"].map((s) => "<w:" + s + ' w:val="single" w:sz="4" w:space="0" w:color="C5CACE"/>').join("") + "</w:tblBorders></w:tblPr></w:style></w:styles>";
})();

// picture(kind, text) draws a diagram, and gives {png, width, height}.
export async function toWord(text, picture) {
  const w = new Writer(picture), zip = new Zip();
  let body = "";
  for (const [n] of plain(text, undefined, true)) body += await w.block(n);
  const letter = /-(US|CA|MX|PH)$/i.test(navigator.language || ""), rel = (id, type, target, more = "") => '<Relationship Id="' + id + '" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/' + type + '" Target="' + esc(target) + '"' + more + "/>", RELS = '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">';
  await zip.set("[Content_Types].xml", HEAD + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/>' + [["document", "document.main"], ["styles", "styles"], ["numbering", "numbering"]].map(([f, t]) => '<Override PartName="/word/' + f + '.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.' + t + '+xml"/>').join("") + "</Types>");
  await zip.set("_rels/.rels", HEAD + RELS + rel("rId1", "officeDocument", "word/document.xml") + "</Relationships>");
  await zip.set("word/document.xml", HEAD + "<w:document " + NS + "><w:body>" + body + '<w:sectPr><w:pgSz w:w="' + (letter ? 12240 : 11906) + '" w:h="' + (letter ? 15840 : 16838) + '"/><w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="708" w:footer="708" w:gutter="0"/></w:sectPr></w:body></w:document>');
  await zip.set("word/styles.xml", STYLES);
  await zip.set("word/numbering.xml", w.numbering());
  await zip.set("word/_rels/document.xml.rels", HEAD + RELS + rel("rId1", "styles", "styles.xml") + rel("rId2", "numbering", "numbering.xml") + [...w.links].map(([a, id]) => rel(id, "hyperlink", a, ' TargetMode="External"')).join("") + w.pictures.map((_, i) => rel("rIdP" + (i + 1), "image", "media/picture" + (i + 1) + ".png")).join("") + "</Relationships>");
  for (const [i, p] of w.pictures.entries()) await zip.set("word/media/picture" + (i + 1) + ".png", p);
  return zip.write();
}
