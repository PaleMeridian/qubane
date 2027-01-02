// The panel on the right: the folders you share with this chat, and the files in its container.
import { EFFORT, exactName, nearest, room } from "/links.js";
import { el } from "/md.js";
import { icon, shape } from "/icons.js";
import { act, amount, app, attempt, confirmed, dialog, line, pop, Problem, say, size, store, toggle } from "/ui.js";
import { hidePanel, panelOpen, review } from "/panel.js";
import { face, openFile } from "/viewer.js";
import { openBrowser } from "/browser.js";
import { openTerminal } from "/terminal.js";
import { bucketDialog, chatMemory } from "/library.js";
import { ABOUT, LEVEL, levelSelect, nameOf, shareDialog, sure } from "/share.js";

const side = document.getElementById("side");
// ---------------------------------------------------------------- open or closed

const small = () => innerWidth <= 980;
const wanted = () => store.get("qubane-files") !== "closed" && !small();
export const filesOpen = () => !side.hidden;
export function toggleFiles(open = side.hidden) {
  if (!small()) store.set("qubane-files", open ? null : "closed");
  const both = innerWidth >= 1900; // both beside the chat need more room
  if (open && !both) hidePanel();
  side.hidden = !open;
  if (!open && !small()) hidePanel(false); // what was open there comes back
  if (open) { showFiles(); loadFiles(); }
  app.filesChanged?.();
}
// The panel for previews takes its place, and gives it back.
export function makeRoom(taken) {
  const open = app.info() && !app.info().parent && wanted() && !(taken && innerWidth < 1900);
  if (open === !side.hidden) return;
  side.hidden = !open;
  if (open) { showFiles(); loadFiles(); }
  app.filesChanged?.();
}
matchMedia("(max-width: 980px)").addEventListener("change", () => makeRoom(panelOpen()));
export const hideFiles = () => { side.hidden = true; };

// ---------------------------------------------------------------- shared folders

export const stateOf = (f) => (f.gone ? "Not found" : f.changes ? f.changes + (f.changes === 1 ? " change" : " changes") + " to review" : LEVEL[f.level]);

async function losing(work) { // changes that aren't applied yet would be lost
  try { return await work(false); } catch (e) {
    if (!e.confirm) throw e;
    if (!(await confirmed("Give up the model's changes?", e.message, "Give them up", { danger: true }))) throw new Problem("Nothing was changed.");
    return work(true);
  }
}
function told(r) {
  if (r?.stopped?.length) say("Stopped programs that were using it: " + r.stopped.join(", "));
  else if (r?.restarted) say("The container had to be restarted.");
}

export function folderDialog(f) { // without a folder: share a new one
  if (!f) return shareDialog();
  const id = app.chat.id, level = levelSelect(f.level), note = el("p", { class: "note" }), careful = el("div", { role: "status" });
  let turn = 0;
  const look = async () => {
    const mine = ++turn;
    note.textContent = ABOUT[level.value];
    note.classList.toggle("careful", level.value === "write");
    if (f.gone) return;
    let texts;
    try { const r = await app.api("POST", "chats/" + id + "/look", { path: f.path, level: level.value }); texts = [r.reason, ...r.warnings].filter(Boolean); } catch (e) { texts = [e.message]; }
    if (mine === turn) careful.replaceChildren(...texts.map((t) => el("p", { class: "careful" }, t)));
  };
  level.addEventListener("change", look);
  const save = attempt(async () => {
    if (level.value !== f.level) { if (!(await sure(f.path, level.value))) return; told(await losing((yes) => app.api("PATCH", "chats/" + id + "/folders/" + f.name, { level: level.value, confirmed: yes }))); }
    box.close();
  });
  const box = dialog({ title: "Folder access" }, el("form", { class: "inside", onsubmit: save },
    el("label", { class: "row" }, el("span", {}, "Folder path"), el("input", { class: "field", name: "path", value: f.path, readonly: "" })),
    el("p", { class: "note hint" }, f.gone ? "Not found. It was deleted, moved or renamed, so the model can't reach it. It comes back if the folder does." : "The model sees it as /shared/" + f.name),
    el("label", { class: "row" }, el("span", {}, "Access for this chat"), level), note, careful,
    el("button", { class: "button wide main", type: "submit" }, "Save access"),
    f.level === "review" && !f.gone && el("button", { class: "button wide quiet", type: "button", onclick: () => { box.close(); attempt(() => review(f))(); } }, icon("git-compare"), f.changes ? "Review " + f.changes + (f.changes === 1 ? " change" : " changes") : "Review changes"),
    el("button", { class: "button wide quiet warn", type: "button", onclick: attempt(async () => { told(await losing((yes) => app.api("DELETE", "chats/" + id + "/folders/" + f.name, { confirmed: yes }))); box.close(); }) }, "Stop sharing")));
  look();
}

function sharedRow(f) {
  const changes = f.changes > 0 && !f.gone;
  return el("div", { class: "shared" }, el("button", { class: "file-row", type: "button", title: f.path, onclick: () => folderDialog(f) }, icon("folder"),
    el("span", {}, el("span", {}, (/\/chats\/[a-z0-9]+\/(workspace|archive)\/files$/.test(f.path) ? f.name.replace(/-/g, " ") : nameOf(f.path))), !changes && el("small", { class: f.gone || f.level === "write" ? "careful" : "" }, stateOf(f))), icon("chevron-right")),
    changes && el("button", { class: "changes-link", type: "button", onclick: attempt(() => review(f)) }, stateOf(f)));
}

// ---------------------------------------------------------------- files in the container

const trees = new Map(); // for each chat, what was read of its files and which folders are open
const treeOf = (id) => { if (!trees.has(id)) trees.set(id, { open: new Set(["workspace"]), lists: new Map(), usage: null }); return trees.get(id); };

async function read(id, key) { // key: "workspace/src" or "archive"
  const [root, ...rest] = key.split("/"), tree = treeOf(id);
  try { tree.lists.set(key, await app.api("POST", "chats/" + id + "/list", { archive: root === "archive", path: rest.join("/") })); } catch (e) {
    if (rest.length) { tree.lists.delete(key); tree.open.delete(key); } else tree.lists.set(key, { entries: [], problem: e.message });
  }
}
let loading = null, again = null;
export async function loadFiles() { // everything that is open, again
  const c = app.info();
  if (!c || c.parent || side.hidden) return;
  const id = c.id, tree = treeOf(id);
  clearTimeout(loading);
  await Promise.all([...tree.open].map((key) => read(id, key)));
  try { tree.usage = await app.api("GET", "chats/" + id + "/usage"); } catch { /* not shown then */ }
  if (app.chat.id === id) showFiles();
}
export const filesMayDiffer = () => { clearTimeout(loading); loading = setTimeout(loadFiles, 1200); };

function branch(id, key, depth) {
  const tree = treeOf(id), found = tree.lists.get(key);
  const pad = (node) => { node.style.setProperty("--depth", depth); return node; };
  if (!found) return [pad(el("p", { class: "hint empty-folder" }, "Looking..."))];
  if (found.problem) return [pad(el("p", { class: "problem empty-folder" }, found.problem))];
  if (!found.entries.length) return [pad(el("p", { class: "hint empty-folder" }, key === "workspace" && app.info()?.expired ? "Its files were deleted, because it wasn't used for a long time" : "Empty"))];
  const rows = found.entries.flatMap(([name, kind]) => {
    const at = key + "/" + name;
    if (kind !== "folder") return [pad(el("button", { class: "file-row file", type: "button", title: "/" + at, disabled: kind !== "file", onclick: attempt(() => openFile("/" + at)) }, icon(face(name)[0]), el("span", {}, name)))];
    const open = tree.open.has(at);
    return [pad(el("button", { class: "file-row file", type: "button", "aria-expanded": String(open), title: "/" + at, onclick: () => unfold(id, at) }, icon(open ? "folder-open" : "folder"), el("span", {}, name))), ...(open ? branch(id, at, depth + 1) : [])];
  });
  if (found.more) rows.push(pad(el("p", { class: "hint empty-folder" }, "and " + found.more.toLocaleString() + " more")));
  return rows;
}
async function unfold(id, key) {
  const tree = treeOf(id);
  if (tree.open.has(key)) { for (const k of [...tree.open]) if (k === key || k.startsWith(key + "/")) tree.open.delete(k); return showFiles(); }
  tree.open.add(key);
  showFiles();
  await read(id, key);
  if (app.chat.id === id) showFiles();
}
async function openFiles(id, archive) {
  const r = await app.api("POST", "chats/" + id + "/open", { archive });
  say((r.opened ? "Opened " : "The folder could not be opened from here. It is ") + r.path);
}
function root(id, key, title, image) {
  const tree = treeOf(id), open = tree.open.has(key), used = tree.usage?.[key];
  return [el("div", { class: "root" }, el("button", { class: "file-row", type: "button", "aria-expanded": String(open), title: key === "archive" ? "Kept when the chat is deleted" : "Deleted with the chat", onclick: () => unfold(id, key) },
    icon(image), el("span", {}, title), icon(open ? "chevron-down" : "chevron-right")), used && el("small", {}, size(used.used_mb)), act("folder-output", "Open the folder", attempt(() => openFiles(id, key === "archive")))), ...(open ? branch(id, key, 0) : [])];
}

export function showFiles() {
  const c = app.info();
  if (!c || c.parent || side.hidden) return;
  if (side.matches(":active")) { clearTimeout(again); again = setTimeout(showFiles, 100); return; }
  const at = side.scrollTop, keyed = (n) => n && (n.getAttribute("aria-label") || n.title || n.textContent), focused = side.contains(document.activeElement) && keyed(document.activeElement);
  const remembered = c.parent ? [] : app.state.buckets.filter((b) => b.everywhere || b.chats.includes(c.id));
  side.replaceChildren(
    el("header", {}, el("h2", {}, "Files"), act("panel-right-close", "Close files", () => toggleFiles(false))),
    el("div", { class: "section" }, el("span", {}, "Shared folders"), act("plus", "Add shared folder", () => folderDialog())),
    ...(c.folders.length ? c.folders.map(sharedRow) : [el("button", { class: "file-row", type: "button", onclick: () => folderDialog() }, "Add a folder")]),
    ...(remembered.length ? [el("div", { class: "section ruled" }, el("span", {}, "Memory"), act("plus", "Connect memory", () => chatMemory())), ...remembered.map((b) => el("div", { class: "shared" }, el("button", { class: "file-row", type: "button", title: b.about, onclick: attempt(() => bucketDialog(b.id)) }, icon("brain"), el("span", {}, el("span", {}, b.name), el("small", {}, Math.round(b.size / b.most * 100) + "% full")), icon("chevron-right"))))] : []),
    el("div", { class: "section ruled" }, el("span", {}, c.offline ? "Container, no internet" : "Container"), act("globe", c.browser?.human ? "You have control of the browser" : "Open its browser", attempt(() => openBrowser()), { class: c.browser?.human ? "yours" : "" }), act("square-terminal", "Open terminal", attempt(() => openTerminal()))),
    ...root(c.id, "workspace", "Workspace", "folder-open"), ...root(c.id, "archive", "Archive", "archive"));
  side.scrollTop = at;
  if (focused) [...side.querySelectorAll("button")].find((n) => keyed(n) === focused)?.focus({ preventScroll: true });
}

// ---------------------------------------------------------------- what is known about the chat

export async function chatInfo(at) {
  const c = { ...app.info() }, id = c.id;
  const rest = el("div", {}, el("p", { class: "hint" }, "Looking..."));
  const box = pop(at, { title: "Chat information", cls: "stats", end: true },
    el("p", { class: "hint" }, exactName(c.model) + ", " + (nearest(c.model, c.effort) === "none" ? "thinking off" : EFFORT[nearest(c.model, c.effort)].toLowerCase() + " effort")), rest,
    line("file-text", "View system prompt", attempt(() => showPrompt(id))));
  if (!box) return;
  const change = async (what) => { await app.api("PATCH", "chats/" + id, what); Object.assign(c, what); await show().catch((e) => say(e.message)); };
  const show = async () => {
    const u = await app.api("GET", "chats/" + id + "/usage"), running = u.container === "running";
    const l = u.limits, most = app.state.machine, all = app.state.settings;
    const limit = (label, name, until, usual = all[name] || most.automatic[name]) => el("label", { class: "limit" }, el("span", {}, label), amount(usual, name === "workspace_gb" ? 1 : 0.5, until, attempt((n) => change({ [name]: n })), c[name]));
    const disk = (name, d) => d && el("div", { class: "disk" }, el("span", {}, name), el("span", { class: "hint" }, size(d.used_mb) + " of " + size(d.total_mb)), el("progress", { max: d.total_mb, value: d.used_mb, "aria-label": name }),
      d.grows && el("p", { class: "hint" }, "It gets the larger size when the container starts again."),
      name === "Workspace" && c.workspace_gb > 0 && c.workspace_gb * 1024 < d.total_mb * 0.9 && el("p", { class: "hint" }, "It can't get smaller again."));
    rest.replaceChildren(...[el("hr"), el("div", { class: "disk" }, el("span", {}, "Container"), el("span", { class: "hint" }, running ? "Running" : u.container ? "Stopped until it's needed" : "Made when it's needed")),
      running && l.used_mb != null && disk("Memory", { used_mb: l.used_mb, total_mb: l.memory_gb * 1024 }), disk("Workspace", u.workspace), disk("Temporary files", u.temp), disk("Archive", u.archive),
      running && line("power", "Stop container", attempt(async () => { await app.api("POST", "chats/" + id + "/stop-container"); say("The container is stopped. It starts again when it's needed."); })),
      !c.parent && el("hr"), !c.parent && limit("Memory limit (GB)", "memory_gb", most.memory_gb), !c.parent && limit("Core limit", "cpus", most.cpus), !c.parent && limit("Workspace (GB)", "workspace_gb", 1024, all.workspace_mb / 1024),
      !c.parent && app.state.bits32_here && el("hr"), !c.parent && app.state.bits32_here && toggle("Allow 32-bit programs", c.bits32, attempt(async (e) => {
        const on = e.target;
        on.disabled = true;
        try { await change({ bits32: on.checked }); } catch (error) { on.checked = !on.checked; throw error; } finally { on.disabled = false; }
      })), !c.parent && app.state.bits32_here && el("p", { class: "hint beside" }, "They could open a channel to Windows that the firewall doesn't see. Changing it restarts the container."), el("hr")].filter(Boolean));
    box.place();
  };
  await show().catch((e) => rest.replaceChildren(el("p", { class: "problem" }, e.message)));
}
async function showPrompt(id) {
  const p = await app.api("GET", "chats/" + id + "/prompt");
  const long = (title, ...inside) => el("details", {}, el("summary", {}, title), ...inside.map((text) => el("p", { class: "prompt" }, text)));
  dialog({ title: "System prompt" }, el("div", { class: "inside told" }, el("p", { class: "prompt" }, p.system),
    el("h3", {}, "Tools the model has here"), ...(p.tools.length ? p.tools.map((t) => long(t.label, t.text, ...t.inputs.map((i) => i.name + ": " + i.text))) : [el("p", { class: "hint" }, "None")]),
    el("h3", {}, "Notes in this chat"), ...(p.notes.length ? p.notes.map((text) => long(text.split("\n")[0].replace(/^(.{80}).+$/, "$1…"), text)) : [el("p", { class: "hint" }, "None yet")]),
    el("h3", {}, "Sent at certain moments"), ...p.moments.map((m) => long(m.when, m.text))));
}

// ---------------------------------------------------------------- how full the context is

export const short = (n) => (n >= 1e6 ? (n / 1e6).toFixed(n % 1e6 ? 2 : 0).replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, "") + "M" : n >= 1000 ? (n / 1000).toFixed(n < 1e5 ? 1 : 0).replace(/\.0$/, "") + "k" : String(n));
export const dollars = (n) => "$" + (n >= 100 ? Math.round(n).toLocaleString() : n.toFixed(2));
export async function usageInfo(at) {
  const c = app.info(), id = c.id, most = room(c), share = c.tokens / most * 100;
  const rest = el("div", {});
  const box = pop(at, { title: "Context usage", cls: "stats", end: true },
    el("p", {}, short(c.tokens) + " of " + short(most) + " tokens, " + (c.tokens && share < 1 ? "less than 1" : Math.round(share)) + "%"),
    c.cost > 0 && el("p", { class: "hint", title: "Replies that you pay for with a key, at list prices, subagents included" }, "Paid by use: about " + dollars(c.cost)),
    el("p", { class: "hint" }, "Summarized by itself at " + app.state.settings.summarize_at_percent + "%"), rest);
  if (!box) return;
  const { fill } = await app.api("GET", "chats/" + id + "/usage").catch(() => ({ fill: [] }));
  if (fill.length < 2) { if (!c.tokens) rest.append(el("p", { class: "hint" }, "Usage starts with your first message.")); return; }
  rest.append(el("hr"), chart(fill));
  box.place();
}
function chart(fill) {
  const W = 250, H = 76, from = fill[0][0], span = fill[fill.length - 1][0] - from || 1, top = Math.max(...fill.map((f) => f[1]));
  const at = ([time, n]) => [(time - from) / span * W, 6 + H - n / top * H], points = fill.map((f) => at(f).map((v) => v.toFixed(1)).join(",")).join(" ");
  const days = span > 86400, when = (time, more) => new Date(time * 1000).toLocaleString(undefined, days ? { day: "numeric", month: "short", ...(more && { hour: "numeric", minute: "2-digit" }) } : { hour: "numeric", minute: "2-digit" });
  const caption = el("p", { class: "hint" }, "Tokens in context"), dot = shape("circle", { r: 3.5, class: "point", visibility: "hidden" });
  const svg = shape("svg", { viewBox: "0 0 250 88", role: "img", "aria-label": "Tokens in context, from " + short(fill[0][1]) + " to " + short(fill[fill.length - 1][1]) },
    shape("path", { class: "rule", d: "M0 6H250M0 44H250M0 82H250" }), shape("polygon", { class: "area", points: "0,82 " + points + " 250,82" }), shape("polyline", { class: "series", points }), dot);
  svg.addEventListener("pointermove", (e) => {
    const r = svg.getBoundingClientRect(), x = (e.clientX - r.left) / r.width * W, near = fill.reduce((a, b) => (Math.abs(at(b)[0] - x) < Math.abs(at(a)[0] - x) ? b : a)), [cx, cy] = at(near);
    dot.setAttribute("cx", cx); dot.setAttribute("cy", cy); dot.setAttribute("visibility", "visible");
    caption.textContent = short(near[1]) + " tokens, " + when(near[0], true);
  });
  svg.addEventListener("pointerleave", () => { dot.setAttribute("visibility", "hidden"); caption.textContent = "Tokens in context"; });
  return el("div", { class: "fill-chart" }, caption, svg, el("div", { class: "axis" }, ...[...new Set([0, .5, 1].map((k) => when(from + span * k)))].map((t) => el("span", {}, t))));
}
