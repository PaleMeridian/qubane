// Shows files in the panel, each in its own way, and draws diagrams.
import { code, el, markdown } from "/md.js";
import { app, bring, closePanel, openPanel, panelOpen } from "/panel.js";
import { act, attempt, line, pop } from "/ui.js";
import { Session } from "/session.js";

const KINDS = { pdf: "pdf", html: "html", htm: "html", svg: "image", png: "image", jpg: "image", jpeg: "image", gif: "image", webp: "image", mmd: "mermaid", mermaid: "mermaid", dot: "dot", gv: "dot", graphviz: "dot", csv: "table", tsv: "table", md: "markdown", markdown: "markdown", docx: "word", docm: "word", dotx: "word", xlsx: "sheet", xlsm: "sheet", xltx: "sheet" };
const TYPES = { svg: "image/svg+xml", png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", gif: "image/gif", webp: "image/webp", pdf: "application/pdf", html: "text/html" };
const ending = (path) => path.split("/").pop().split(".").slice(1).pop()?.toLowerCase() || "";
export const kindOf = (path) => KINDS[ending(path)];

// ---------------------------------------------------------------- diagrams

let frame = null, drawnBy = "", count = 0;
const jobs = new Map(), drawn = new Map();
const dark = () => getComputedStyle(document.documentElement).colorScheme.includes("dark");
function studio() {
  if (drawnBy !== app.state.drawing) { document.querySelector("iframe.studio")?.remove(); frame = null; drawnBy = app.state.drawing; } // Qubane was started again
  if (frame) return frame;
  const mine = frame = new Promise((done, fail) => {
    const f = el("iframe", { src: app.state.drawing, sandbox: "allow-scripts", class: "studio", title: "Drawing", tabindex: "-1" });
    addEventListener("message", (e) => {
      if (e.source !== f.contentWindow) return;
      if (e.data.ready) { clearTimeout(late); return done(f); }
      const job = jobs.get(e.data.id);
      jobs.delete(e.data.id);
      if (typeof e.data.svg === "string") job?.done(e.data.svg); else job?.fail(new Error(String(e.data.error)));
    });
    const late = setTimeout(() => { f.remove(); if (frame === mine) frame = null; fail(new Error("Drawing took too long.")); }, 30000); // it didn't load, so the next one tries again
    document.body.append(f);
  });
  return mine;
}
export function drawing(kind, text, night = dark()) { // gives {src, svg}: an SVG used as a picture can't run anything
  const name = kind + night + text;
  if (!drawn.has(name)) drawn.set(name, (async () => {
    const f = await studio(), id = ++count;
    const svg = await new Promise((done, fail) => { jobs.set(id, { done, fail }); setTimeout(() => fail(new Error("Drawing took too long.")), 20000); f.contentWindow.postMessage({ id, kind, text, dark: night }, "*"); });
    return { svg: sized(svg), src: svgAddress(sized(svg)) };
  })().catch((e) => { drawn.delete(name); throw e; }));
  return drawn.get(name);
}
// Not as a blob: that would count as a part of Qubane's page when it's opened in a tab, scripts and all.
const svgAddress = (svg) => "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg);
function sized(svg) { // Mermaid gives a width of 100%, which a picture has no use for
  const box = svg.match(/viewBox="[-\d.]+ [-\d.]+ ([\d.]+) ([\d.]+)"/);
  return box && /<svg[^>]*width="100%"/.test(svg) ? svg.replace(/(<svg[^>]*)width="100%"/, '$1width="' + box[1] + '" height="' + box[2] + '"') : svg;
}
export function diagram(text, language) { // a ```mermaid or ```dot block in a message
  const kind = { mermaid: "mermaid", dot: "dot", graphviz: "dot" }[language];
  if (!kind || text.length > 50000) return null;
  const box = el("div", { class: "diagram" }, code(text, language));
  drawing(kind, text).then(({ src }) => box.replaceChildren(el("button", { class: "picture", type: "button", "aria-label": "Open the diagram", onclick: () => openText(text, kind, "Diagram") }, el("img", { src, alt: "Diagram" }))),
    (e) => box.append(el("p", { class: "hint" }, "This diagram could not be drawn: " + e.message.split("\n")[0])));
  return box;
}
export function blockTools(text, language) { // other code blocks that can be shown
  const kind = { html: "html", svg: "svg", csv: "table", tsv: "table", markdown: "markdown", md: "markdown" }[language];
  return kind && text.length > 20 ? el("button", { class: "copy look", type: "button", onclick: () => openText(text, kind, language === "html" ? "Page" : "Preview") }, "Preview") : null;
}

// ---------------------------------------------------------------- opening

const download = (blob, name) => { const a = el("a", { href: URL.createObjectURL(blob), download: name }); a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 10000); };

const FACES = { image: ["file-image", "Image"], table: ["file-spreadsheet", "Table"], sheet: ["file-spreadsheet", "Table"], word: ["file-text", "Document"], markdown: ["file-text", "Document"], pdf: ["file-text", "Document"], html: ["globe", "Page"], mermaid: ["file-image", "Diagram"], dot: ["file-image", "Diagram"] };
const CODE = /\.(js|mjs|ts|tsx|jsx|css|py|rs|go|c|h|cpp|java|sh|json|ya?ml|toml|php|rb|sql|xml|vue|swift|kt)$/i;
export const face = (path) => FACES[kindOf(path)] || (CODE.test(path) ? ["file-code", "Code"] : ["file", "File"]); // its icon, and what it is
export const format = (path) => ending(path).toUpperCase();
const fetched = async (cid, path, awake) => { // awake: not when the container would have to start for it
  const r = await fetch("/api/chats/" + cid + "/file", { method: "POST", headers: { "X-Qubane-Key": app.key(), "Content-Type": "application/json" }, body: JSON.stringify({ path, awake }) });
  if (!r.ok) throw new Error((await r.json()).error);
  return r.arrayBuffer();
};
const saved = async (cid, path) => { const s = sessions.get("file-" + path); if (s?.cid === cid && s.view.dirty() && !(await s.save())) return s.now(); return fetched(cid, path); }; // with what you typed just now
export async function downloadFile(cid, path) { download(new Blob([await saved(cid, path)]), path.split("/").pop()); }
export async function downloadAll(cid, paths, name) { // as one zip file
  const { Zip } = await import("/zip.js"), zip = new Zip(), lost = [];
  for (const path of paths) {
    const file = path.split("/").pop(), dot = file.lastIndexOf(".") > 0 ? file.lastIndexOf(".") : file.length;
    let free = file;
    for (let n = 2; zip.has(free); n++) free = file.slice(0, dot) + " (" + n + ")" + file.slice(dot);
    try { await zip.set(free, new Uint8Array(await saved(cid, path))); } catch (e) { lost.push(file + ": " + e.message); }
  }
  if (lost.length < paths.length) download(new Blob([zip.write()], { type: "application/zip" }), name.replace(/[\\/:*?"<>|\x00-\x1f]+/g, " ").trim().slice(0, 80) + ".zip");
  if (lost.length) app.say((lost.length < paths.length ? "Not in the download: " : "") + lost.join(", "));
}

export async function openFile(path, title, behind = false) {
  const cid = app.chat.id, name = path.split("/").pop();
  await show({ key: "file-" + path, title: title || name, sub: path, kind: kindOf(path) || "text", name, get: (awake) => fetched(cid, path, awake), path, cid, behind });
}
export function openText(text, kind, title) {
  const names = { html: "page.html", svg: "picture.svg", table: "table.csv", mermaid: "diagram.mmd", dot: "diagram.dot", markdown: "text.md" };
  return show({ key: "text", title, kind: kind === "svg" ? "image" : kind, name: names[kind] || "text.txt", get: async () => new TextEncoder().encode(text).buffer, text, cid: app.chat.id }).catch((e) => app.say(e.message));
}

const tabOf = (what) => ({ key: what.key, title: what.title, name: what.path ? what.name : what.title, image: face(what.name)[0], sub: what.sub });

// Documents stay open: they follow what the model does to them, and the pencil lets you change them.
const sessions = new Map(); // the tab's key -> its session
const MAKE = { markdown: async (o) => (await import("/doc.js")).docView(o), word: async (o) => (await import("/word.js")).wordView(o), sheet: async (o) => (await import("/sheet.js")).sheetView(o) };
const MOST_WRITING = 400000; // bytes of Markdown. A longer one is only shown as it's written
async function openDocument(what) {
  const open = sessions.get(what.key);
  if (open && panelOpen(what.key)) { if (!what.behind) bring(what.key); return open.refresh(); } // you may be typing in it
  openPanel({ ...tabOf(what), behind: what.behind, body: el("p", { class: "hint" }, "Opening...") });
  const word = el("span", { class: "hint saved", role: "status" }), actions = el("span", { class: "actions" }), folder = what.path.match(/^\/shared\/([^/]+)/)?.[1];
  const level = () => app.info()?.folders.find((f) => f.name === folder)?.level, had = level(), closed = () => what.path.startsWith("/skills/") || level() === "read" || !!had && !level();
  let locked = closed();
  const s = new Session({ cid: what.cid, path: what.path, get: what.get, make: MAKE[what.kind], keep: async () => download(new Blob([await s.now()]), what.name), status: (t) => { word.textContent = t === "Not saved" || s.edit && t !== "Editing" ? t : ""; } });
  s.key = what.key;
  const old = () => show(what, true), menu = (e) => pop(e.currentTarget, { title: "Document", end: true },
    what.kind === "markdown" && line("file-text", "Save as Word", attempt(async () => download(new Blob([await (await import("/toword.js")).toWord((await import("/doc.js")).withoutFront(s.view.text()), picture)]), what.name.replace(/\.[^.]+$/, "") + ".docx"))),
    line("folder-output", "Download", attempt(async () => { if (s.edit) await s.save(); await s.keep(); })),
    what.kind === "markdown" && line("file-code", "Show the Markdown", attempt(async () => { if (await s.leave()) await old(); })));
  const head = () => actions.replaceChildren(word, ...[!locked && !s.view?.fixed && (s.edit ? el("button", { class: "button small", type: "button", onclick: () => turn(false) }, "Done") : act("pencil", "Edit", () => turn(true))), act("ellipsis", "More", menu)].filter(Boolean));
  const turn = async (on) => { if (on && s.view.fixed) app.say(s.view.fixed); else if (on || await s.leave()) s.setEdit(on); head(); }; // it may have become one that can't be edited
  s.access = () => { // you may have changed what the model can do with its folder
    if (what.cid !== app.info()?.id || closed() === locked) return;
    locked = !locked;
    if (locked && s.edit) { s.setEdit(false); if (!s.view.dirty()) app.say(what.name + " can only be read now, because you changed the access to its folder."); }
    head();
  };
  try {
    const bytes = new Uint8Array(await what.get());
    if (!panelOpen(what.key)) return;
    if (what.kind === "markdown" && (bytes.length > MOST_WRITING || bytes.subarray(0, 8192).includes(0))) return show(what, true);
    s.make = async (o) => { // on the page first: a frame only starts there
      const view = await MAKE[what.kind](o);
      head();
      openPanel({ ...tabOf(what), fill: true, actions: [actions], body: view.node, plain: what.kind !== "markdown", hold: () => s.leave(), onclose: () => { if (sessions.get(what.key) === s) sessions.delete(what.key); return s.close(); } });
      return view;
    };
    await s.open(bytes);
    if (panelOpen(what.key)) sessions.set(what.key, s);
    if (s.view.fixed) { head(); app.say(s.view.fixed); }
  } catch (e) {
    openPanel({ ...tabOf(what), fill: true, actions: [el("button", { class: "bare", type: "button", onclick: attempt(async () => download(new Blob([await what.get()]), what.name)) }, "Download")], body: el("p", { class: "problem" }, "It could not be shown: " + e.message) });
  }
}
export const accessMayDiffer = () => { for (const s of sessions.values()) s.access(); };
async function picture(kind, text) { // a diagram as a PNG, which every Word can show
  const { src } = await drawing(kind, text, false), img = new Image();
  img.src = src;
  await img.decode();
  const canvas = el("canvas"), width = img.naturalWidth || 600, height = img.naturalHeight || 400, sharp = Math.min(2, 4000 / Math.max(width, height));
  canvas.width = width * sharp; canvas.height = height * sharp;
  const c = canvas.getContext("2d");
  c.fillStyle = "white"; c.fillRect(0, 0, canvas.width, canvas.height);
  c.drawImage(img, 0, 0, canvas.width, canvas.height);
  return { png: new Uint8Array(await (await new Promise((done) => canvas.toBlob(done, "image/png"))).arrayBuffer()), width, height };
}

const turns = new Map(); // the tab's key -> how often something was shown there: what comes late doesn't take the place of what came after it
async function show(what, source = false, libraries = false) {
  if (what.path && !source && MAKE[what.kind]) return openDocument(what);
  if (["doc", "xls", "ppt", "pptx"].includes(ending(what.name))) what.old = ending(what.name) === "pptx" ? "PowerPoint files can't be shown here." : "This is an older Office format, which can't be shown here.";
  const turn = (turns.get(what.key) || 0) + 1, late = () => turns.get(what.key) !== turn;
  turns.set(what.key, turn);
  openPanel({ ...tabOf(what), behind: what.behind, body: el("p", { class: "hint" }, "Opening...") });
  let data;
  try { data = await what.get(); } catch (e) { if (!late()) openPanel({ ...tabOf(what), fill: true, body: el("p", { class: "problem" }, e.message) }); return; }
  if (!panelOpen(what.key) || late()) return;
  const end = ending(what.name), bytes = new Uint8Array(data), binary = what.kind === "pdf" || (what.kind === "image" && end !== "svg") || bytes.subarray(0, 8192).includes(0);
  const text = binary ? null : new TextDecoder().decode(data), blob = new Blob([data], { type: TYPES[end] || "application/octet-stream" });
  const rendered = !source && !(what.kind === "text"), long = what.kind === "markdown" && bytes.length > MOST_WRITING;
  const button = (name, title, onclick) => el("button", { class: "bare", type: "button", title, onclick: app.attempt(async () => onclick()) }, name);
  const actions = [
    !binary && what.kind !== "text" && !long && button(source ? "Rendered" : "Source", source ? "Show it as it's meant to look" : "Show the text behind it", () => show(what, !source, libraries)),
    text !== null && button("Copy", "Copy the text", async () => { await navigator.clipboard.writeText(text); app.say("Copied."); }),
    button("Download", "Save it on your PC", () => download(blob, what.name)),
    what.path && button("Reload", "Read the file again", () => show(what, source, libraries)),
  ].filter(Boolean);
  let body, plain = false, onclose;
  try {
    if (long && text !== null) body = el("div", {}, el("p", { class: "hint" }, "This text is too long to show it formatted."), code(text.length > 1e6 ? text.slice(0, 1e6) + "\n[...]" : text, ""));
    else if (!rendered) body = text === null ? el("p", { class: "hint" }, (what.old || "This isn't a text file.") + " Download it to open it with another program.") : code(text.length > 1e6 ? text.slice(0, 1e6) + "\n[...]" : text, { py: "python", js: "javascript", ts: "typescript", sh: "bash", yml: "yaml", mmd: "", rs: "rust" }[end] ?? (what.kind === "html" ? "html" : end));
    else if (what.kind === "pdf") ({ body, onclose } = await pdf(bytes));
    else if (what.kind === "image") { const src = end === "svg" ? svgAddress(text) : URL.createObjectURL(blob); body = el("div", { class: "sheet" }, el("img", { src, alt: what.name, onerror: (e) => e.target.replaceWith(el("p", { class: "problem" }, "It could not be shown: This isn't a picture that can be read.")) })); onclose = () => URL.revokeObjectURL(src); }
    else if (what.kind === "html") { ({ body } = await page(what, text, libraries, () => show(what, false, true))); plain = true; }
    else if (what.kind === "table") body = table(text, end === "tsv" ? "\t" : null);
    else if (what.kind === "markdown") body = markdown(text);
    else { const d = await drawing(what.kind, text); body = el("div", { class: "sheet" }, el("img", { src: d.src, alt: what.title })); actions.splice(2, 0, button("Save SVG", "Save the drawing", () => download(new Blob([d.svg], { type: "image/svg+xml" }), "diagram.svg"))); }
  } catch (e) { body = el("div", {}, el("p", { class: "problem" }, "It could not be shown: " + e.message), text !== null && code(text, "")); }
  if (late()) return onclose?.();
  openPanel({ ...tabOf(what), fill: true, actions, body, onclose, plain });
}

// ---------------------------------------------------------------- pages and apps

async function page(what, text, libraries, allow) {
  const { url } = await app.api("POST", "chats/" + what.cid + "/preview", { ...(what.path ? { path: what.path } : { text }), libraries });
  const wants = !libraries && !app.info()?.offline && /https?:\/\/(cdnjs\.cloudflare|cdn\.jsdelivr|unpkg|esm\.sh|cdn\.tailwindcss|fonts\.g)/.test(text);
  return { body: el("div", { class: "page" }, app.info()?.offline && /<script|\son\w+=/i.test(text) && el("p", { class: "ribbon" }, "Scripts in this page don't run while the internet is off for this chat."), wants && el("p", { class: "ribbon" }, "This page wants to load libraries from the internet. ", el("button", { class: "link", type: "button", onclick: allow }, "Allow it")),
    el("iframe", { src: url, sandbox: "allow-scripts allow-modals allow-pointer-lock", title: what.title })) };
}

export async function openApp(port, title, behind = false) {
  const cid = app.chat.id, key = "app-" + port;
  const { url } = await app.api("POST", "chats/" + cid + "/apps", { port });
  const view = el("iframe", { src: url, sandbox: "allow-scripts allow-same-origin allow-forms allow-modals allow-downloads allow-pointer-lock", title: title || "App" });
  openPanel({ key, title: title || "App", image: "globe", behind, sub: "Port " + port + " in the container", plain: true, body: el("div", { class: "page" }, view), actions: [
    el("button", { class: "bare", type: "button", onclick: () => { view.src = url; } }, "Reload"),
    el("a", { class: "bare", href: "/tab.html#" + encodeURIComponent(url), target: "_blank", rel: "noopener noreferrer" }, "In a tab"),
    el("button", { class: "bare", type: "button", title: "Close its address on your PC. The app goes on running in the container.", onclick: app.attempt(async () => { await app.api("DELETE", "chats/" + cid + "/apps/" + port); closePanel(key); }) }, "Disconnect")] });
}

// ---------------------------------------------------------------- PDF

async function pdf(bytes) {
  const lib = await import("/vendor/pdfjs/pdf.min.mjs");
  lib.GlobalWorkerOptions.workerSrc = "/vendor/pdfjs/pdf.worker.min.mjs";
  const task = lib.getDocument({ data: bytes.slice(), cMapUrl: "/vendor/pdfjs/cmaps/", cMapPacked: true, standardFontDataUrl: "/vendor/pdfjs/standard_fonts/", isEvalSupported: false, enableXfa: false, useWasm: false });
  const doc = await task.promise, pages = el("div", { class: "pdf" }), first = await doc.getPage(1);
  let zoom = 1;
  const width = () => Math.max(280, Math.min(1100, (document.getElementById("view").clientWidth || 600) - 40));
  const base = first.getViewport({ scale: 1 }).width, holders = [];
  const draw = async (h) => {
    const wanted = (width() / base) * zoom;
    if (h.drawn === wanted) return;
    h.drawn = wanted;
    const p = await doc.getPage(h.n), viewport = p.getViewport({ scale: wanted }), sharp = devicePixelRatio || 1;
    const canvas = el("canvas", {});
    canvas.width = viewport.width * sharp; canvas.height = viewport.height * sharp;
    canvas.style.width = viewport.width + "px"; canvas.style.height = viewport.height + "px";
    h.node.style.width = viewport.width + "px"; h.node.style.height = viewport.height + "px";
    h.node.style.setProperty("--scale-factor", wanted); h.node.style.setProperty("--total-scale-factor", wanted);
    await p.render({ canvas, canvasContext: canvas.getContext("2d"), viewport, transform: sharp === 1 ? null : [sharp, 0, 0, sharp, 0, 0] }).promise;
    if (h.drawn !== wanted) return;
    const words = el("div", { class: "textLayer" });
    h.node.replaceChildren(canvas, words);
    await new lib.TextLayer({ textContentSource: p.streamTextContent(), container: words, viewport }).render().catch(() => {});
  };
  const near = new IntersectionObserver((all) => { for (const e of all) if (e.isIntersecting) draw(holders[e.target.dataset.n - 1]).catch(() => {}); }, { rootMargin: "800px" });
  const shape = first.getViewport({ scale: 1 });
  for (let n = 1; n <= doc.numPages; n++) {
    const node = el("div", { class: "leaf", "data-n": n, "aria-label": "Page " + n });
    node.style.width = width() + "px"; node.style.height = (width() * shape.height) / shape.width + "px";
    holders.push({ n, node });
    pages.append(node);
    near.observe(node);
  }
  const set = (z) => { zoom = Math.min(4, Math.max(0.4, z)); label.textContent = Math.round(zoom * 100) + "%"; for (const h of holders) { const r = h.node.getBoundingClientRect(); if (r.bottom > -800 && r.top < innerHeight + 800) draw(h).catch(() => {}); else { h.node.style.width = width() * zoom + "px"; h.node.style.height = (width() * zoom * shape.height) / shape.width + "px"; } } };
  const label = el("span", {}, "100%");
  const bar = el("div", { class: "pdf-bar" }, doc.numPages + (doc.numPages === 1 ? " page" : " pages"), el("span", { class: "space" }), el("button", { class: "bare", type: "button", "aria-label": "Smaller", onclick: () => set(zoom / 1.2) }, "−"), label, el("button", { class: "bare", type: "button", "aria-label": "Larger", onclick: () => set(zoom * 1.2) }, "+"));
  return { body: el("div", {}, bar, pages), onclose: () => { near.disconnect(); task.destroy(); } };
}

// ---------------------------------------------------------------- tables

export function parseTable(text, mark) {
  const start = text.slice(0, 5000), tell = (c) => start.split("\n")[0].split(c).length;
  mark ??= [",", ";", "\t", "|"].sort((a, b) => tell(b) - tell(a))[0];
  const rows = [];
  let row = [], cell = "", quoted = false;
  for (let i = 0; i < text.length && rows.length < 200000; i++) {
    const c = text[i];
    if (quoted) { if (c === '"') { if (text[i + 1] === '"') { cell += '"'; i++; } else quoted = false; } else cell += c; }
    else if (c === '"' && !cell) quoted = true;
    else if (c === mark) { row.push(cell); cell = ""; }
    else if (c === "\n" || c === "\r") { if (c === "\r" && text[i + 1] === "\n") i++; row.push(cell); cell = ""; if (row.length > 1 || row[0]) rows.push(row); row = []; }
    else cell += c;
  }
  if (cell || row.length) { row.push(cell); rows.push(row); }
  return rows;
}
const number = (s) => { const t = String(s).trim().replace(/^[$€£]|%$/g, "").replace(/(\d),(?=\d{3}(\D|$))/g, "$1"); return t && /^[-+]?(\d+\.?\d*|\.\d+)(e[-+]?\d+)?$/i.test(t) ? Number(t) : NaN; };

function table(text, mark) {
  const [head = [], ...rows] = parseTable(text.replace(/^\uFEFF/, ""), mark);
  const width = Math.max(head.length, ...rows.slice(0, 1000).map((r) => r.length));
  const numeric = Array.from({ length: width }, (_, i) => { const some = rows.slice(0, 500).map((r) => r[i] ?? "").filter((v) => v !== ""); return some.length > 0 && some.filter((v) => !isNaN(number(v))).length > some.length * 0.9; });
  let order = rows, by = -1, up = true, most = 500, filter = "";
  const body = el("tbody", {}), info = el("span", { class: "hint" }), more = el("button", { class: "link", type: "button", onclick: () => { most *= 4; fill(); } }, "Show more");
  const fill = () => {
    const found = filter ? order.filter((r) => r.some((v) => v.toLowerCase().includes(filter))) : order;
    body.replaceChildren(...found.slice(0, most).map((r) => el("tr", {}, ...Array.from({ length: width }, (_, i) => el("td", { class: numeric[i] ? "to-right" : "" }, r[i] ?? "")))));
    info.textContent = found.length.toLocaleString() + (found.length === 1 ? " row" : " rows") + (found.length > most ? ", the first " + most.toLocaleString() + " are shown" : "");
    more.hidden = found.length <= most;
  };
  const heads = Array.from({ length: width }, (_, i) => el("th", { class: numeric[i] ? "to-right" : "", "aria-sort": "none" }, el("button", { type: "button", onclick: () => {
    up = by === i ? !up : true; by = i;
    const value = (r) => (numeric[i] ? number(r[i]) : (r[i] ?? "").toLowerCase());
    order = [...rows].sort((a, b) => { const x = value(a), y = value(b); if (numeric[i] && (isNaN(x) || isNaN(y))) return isNaN(x) - isNaN(y); return (x < y ? -1 : x > y ? 1 : 0) * (up ? 1 : -1); });
    heads.forEach((h, n) => h.setAttribute("aria-sort", n === i ? (up ? "ascending" : "descending") : "none"));
    fill();
  } }, head[i] || "Column " + (i + 1))));
  fill();
  const plot = el("div", { class: "plot" });
  const columns = Array.from({ length: width }, (_, i) => [i, head[i] || "Column " + (i + 1)]), numbers = columns.filter(([i]) => numeric[i]);
  const pick = (label, list, value) => el("label", {}, label + " ", el("select", {}, ...list.map(([v, t]) => el("option", { value: v, selected: String(v) === String(value) }, t))));
  const kind = pick("Chart", [["", "none"], ["line", "line"], ["bar", "bars"], ["scatter", "points"]], ""), x = pick("across", [["", "row number"], ...columns], numeric[0] === false ? 0 : ""), y = pick("up", numbers, (numbers.find(([i]) => i !== 0) || numbers[0])?.[0]);
  const chart = () => {
    const [k, a, b] = [kind, x, y].map((l) => l.querySelector("select").value);
    x.hidden = y.hidden = !k;
    const points = k ? order.map((r, n) => [a === "" ? n + 1 : numeric[a] ? number(r[a]) : r[a], number(r[b])]).filter((p) => !isNaN(p[1])) : [];
    plot.replaceChildren(...(k ? [draw(k, points, a !== "" && !numeric[a])] : []), ...(k === "bar" && points.length > MOST_BARS ? [el("p", { class: "hint" }, "Only the first " + MOST_BARS + " of " + points.length.toLocaleString() + " rows are drawn as bars.")] : []));
  };
  for (const l of [kind, x, y]) l.addEventListener("change", chart);
  chart();
  return el("div", { class: "data" }, el("div", { class: "data-bar" }, el("input", { class: "field", type: "search", placeholder: "Find in the table", "aria-label": "Find in the table", oninput: (e) => { filter = e.target.value.toLowerCase(); fill(); } }), numbers.length > 0 && [kind, x, y]), plot,
    el("div", { class: "scroll" }, el("table", {}, el("thead", {}, el("tr", {}, ...heads)), body)), el("p", {}, info, " ", more));
}

const MOST_BARS = 200;
function draw(kind, points, names) { // a small chart: one series, with a value on hover
  const W = 760, H = 280, L = 62, B = 34, T = 12, R = 12;
  if (kind === "bar") points = points.slice(0, MOST_BARS);
  if (points.length > 5000) { const step = Math.ceil(points.length / 5000); points = points.filter((_, i) => i % step === 0); }
  if (!points.length) return el("p", { class: "hint" }, "There are no numbers to draw.");
  const svg = (tag, attributes, ...inside) => { const n = document.createElementNS("http://www.w3.org/2000/svg", tag); for (const [a, v] of Object.entries(attributes)) n.setAttribute(a, v); n.append(...inside); return n; };
  if (!names && kind === "line") points.sort((a, b) => a[0] - b[0]);
  const xs = points.map((p, i) => (names || kind === "bar" ? i : p[0])), ys = points.map((p) => p[1]);
  const least = (l) => l.reduce((a, b) => Math.min(a, b), Infinity), most = (l) => l.reduce((a, b) => Math.max(a, b), -Infinity);
  let [x0, x1, y0, y1] = [least(xs), most(xs), least(ys), most(ys)];
  if (kind === "bar") { y0 = Math.min(0, y0); y1 = Math.max(0, y1); x0 -= 0.5; x1 += 0.5; }
  if (x0 === x1) { x0 -= 1; x1 += 1; } if (y0 === y1) { y0 -= 1; y1 += 1; }
  const step = (() => { const raw = (y1 - y0) / 5, p = 10 ** Math.floor(Math.log10(raw)); return [1, 2, 2.5, 5, 10].map((m) => m * p).find((s) => s >= raw); })();
  y0 = Math.floor(y0 / step) * step; y1 = Math.ceil(y1 / step) * step;
  const X = (v) => L + ((v - x0) / (x1 - x0)) * (W - L - R), Y = (v) => H - B - ((v - y0) / (y1 - y0)) * (H - B - T);
  const short = (v) => (Math.abs(v) >= 1e6 || (Math.abs(v) < 0.001 && v) ? v.toExponential(1) : String(+v.toFixed(4)));
  const out = svg("svg", { viewBox: "0 0 " + W + " " + H, role: "img" });
  for (let i = 0; i <= 12 && y0 + i * step <= y1 + step / 2; i++) { const v = y0 + i * step; out.append(svg("line", { x1: L, x2: W - R, y1: Y(v), y2: Y(v), class: "rule" }), svg("text", { x: L - 8, y: Y(v) + 4, "text-anchor": "end" }, short(v))); }
  const marks = names || kind === "bar" ? [...new Set([0, 0.25, 0.5, 0.75, 1].map((f) => Math.round(f * (points.length - 1))))].map((i) => [i, String(points[i][0]).slice(0, 14)]) : [0, 0.25, 0.5, 0.75, 1].map((f) => [x0 + f * (x1 - x0), short(x0 + f * (x1 - x0))]);
  marks.forEach(([v, t], i) => out.append(svg("text", { x: X(v), y: H - 12, "text-anchor": kind === "bar" ? "middle" : i === 0 ? "start" : i === marks.length - 1 ? "end" : "middle" }, t)));
  const tip = (p) => svg("title", {}, p[0] + ": " + p[1]);
  if (kind === "line") out.append(svg("polyline", { points: points.map((p, i) => X(xs[i]).toFixed(1) + "," + Y(p[1]).toFixed(1)).join(" "), class: "series" }));
  if (kind === "bar") { const w = Math.max(1, ((W - L - R) / points.length) * 0.75); points.forEach((p, i) => out.append(svg("rect", { x: X(i) - w / 2, width: w, y: Math.min(Y(p[1]), Y(0)), height: Math.max(1, Math.abs(Y(p[1]) - Y(0))), class: "fill" }, tip(p)))); }
  else if (kind === "scatter" || points.length <= 60) points.forEach((p, i) => out.append(svg("circle", { cx: X(xs[i]), cy: Y(p[1]), r: 3.5, class: "fill" }, tip(p))));
  return out;
}
