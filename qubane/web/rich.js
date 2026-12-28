// Math (KaTeX) and code colors (highlight.js). Both are loaded from Qubane itself, and only when something needs them.
import { el } from "/md.js";

const loading = new Map();
function script(src) {
  if (!loading.has(src)) loading.set(src, new Promise((done, fail) => document.head.append(el("script", { src, onload: done, onerror: fail }))));
  return loading.get(src);
}

const drawn = new Map(); // while a reply streams in, the same formula is drawn again and again
function put(node, tex, display) {
  const name = (display ? "d" : "i") + tex;
  if (!drawn.has(name)) {
    const made = document.createElement("span");
    try { window.katex.render(tex, made, { displayMode: display, throwOnError: true, trust: false, strict: false, maxSize: 60, maxExpand: 500 }); } catch (e) { made.append(el("span", { class: "broken", title: e.message }, tex)); }
    if (drawn.size > 2000) drawn.clear();
    drawn.set(name, made);
  }
  node.replaceChildren(...drawn.get(name).cloneNode(true).childNodes);
}
export function math(node, tex, display) {
  if (window.katex) return put(node, tex, display);
  if (!loading.has("css")) { loading.set("css", true); document.head.append(el("link", { rel: "stylesheet", href: "/vendor/katex/katex.min.css" })); }
  script("/vendor/katex/katex.min.js").then(() => put(node, tex, display), () => {});
}

export async function mathml(tex, display) { // for Word
  await script("/vendor/katex/katex.min.js");
  return new DOMParser().parseFromString(window.katex.renderToString(tex, { displayMode: display, output: "mathml", throwOnError: true, trust: false, strict: false, maxSize: 60, maxExpand: 500 }), "text/html").querySelector("math");
}

let highlighter = null;
const colored = new Map();
function paint(node, text, language) {
  const name = language + "\n" + text;
  if (!colored.has(name)) {
    const { language: known, _emitter: emitter } = highlighter.highlight(text, { language, ignoreIllegals: true });
    if (!known || !emitter?.rootNode) return;
    const build = (n) => (typeof n === "string" ? n : el("span", { class: n.scope ? "hl-" + n.scope.split(".")[0] : "" }, ...n.children.map(build)));
    if (colored.size > 500) colored.clear();
    colored.set(name, el("span", {}, ...emitter.rootNode.children.map(build)));
  }
  node.replaceChildren(...colored.get(name).cloneNode(true).childNodes);
}
export function colors(node, text, language) {
  if (!language || text.length > 60000) return;
  const go = () => { if (highlighter.getLanguage(language)) paint(node, text, language); };
  if (highlighter) return go();
  import("/vendor/highlight/highlight.min.js").then((m) => { highlighter = m.default; go(); }, () => {});
}
