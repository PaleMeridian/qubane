// The list of chats on the left, with folders, pins and search.
import { el } from "/md.js";
import { icon } from "/icons.js";
import { showTasks } from "/tasks.js";
import { act, app, askName, attempt, confirmed, dialog, line, pop, say, store } from "/ui.js";

const nav = document.getElementById("chats");
const folded = new Set(JSON.parse(store.get("qubane-folded") || "[]")); // "Folders", "Chats" and the folders that are closed
let filter = "", finding = false, dragged = null, stale = false, again = null;

const NARROW = 720;
export function toggleRail(open = nav.hidden || !nav.offsetWidth || (innerWidth <= NARROW && !nav.classList.contains("shown"))) {
  if (innerWidth <= NARROW) nav.classList.toggle("shown", open);
  else { nav.hidden = !open; store.set("qubane-rail", open ? null : "closed"); }
  document.body.classList.toggle("no-rail", nav.hidden);
}
export const hideRail = () => nav.classList.remove("shown");
nav.hidden = store.get("qubane-rail") === "closed";
document.body.classList.toggle("no-rail", nav.hidden);
addEventListener("resize", () => { if (innerWidth <= NARROW) nav.hidden = false; else { nav.hidden = store.get("qubane-rail") === "closed"; hideRail(); } document.body.classList.toggle("no-rail", nav.hidden); });
if (innerWidth <= NARROW) nav.hidden = false;

const chats = () => [...app.state.chats.values()].filter((c) => !c.parent && !c.unused).sort((a, b) => b.pinned - a.pinned || b.talked - a.talked);
const change = (c, values) => app.api("PATCH", "chats/" + c.id, values);

// ---------------------------------------------------------------- moving chats

function drop(node, work) { // lets a chat be dropped here
  node.addEventListener("dragover", (e) => { if (!dragged) return; e.preventDefault(); e.stopPropagation(); node.classList.add("drop"); });
  node.addEventListener("dragleave", () => node.classList.remove("drop"));
  node.addEventListener("drop", (e) => {
    if (!dragged) return;
    e.preventDefault(); e.stopPropagation();
    node.classList.remove("drop");
    const c = dragged;
    settle();
    attempt(() => work(c))();
  });
  return node;
}
function settle() { dragged = null; if (stale) { stale = false; showChats(); } }
const move = async (c, place) => {
  if (c.place === place) return;
  folded.delete(place || "Chats"); if (place) folded.delete("Folders");
  remember();
  await change(c, { place });
};
const remember = () => store.set("qubane-folded", folded.size ? JSON.stringify([...folded]) : null);

function newPlace(members = [], name = "New folder") {
  askName("New folder", name, "Create folder", async (text) => {
    const { id } = await app.api("POST", "places", { name: text });
    for (const c of members) await move(c, id);
  });
}
function editPlace(p) {
  const box = askName("Rename folder", p.name, "Save", (name) => app.api("PATCH", "places/" + p.id, { name }),
    el("button", { class: "button wide quiet warn", type: "button", onclick: attempt(async () => { await app.api("DELETE", "places/" + p.id); box.close(); }) }, chats().some((c) => c.place === p.id) ? "Remove folder and keep its chats" : "Remove empty folder"));
}
function moveDialog(c) {
  const to = (place) => attempt(async () => { await move(c, place); box.close(); });
  const box = dialog({ title: "Move to folder", cls: "small" }, el("div", { class: "inside list" },
    ...app.state.places.map((p) => el("button", { class: "choice", type: "button", onclick: to(p.id) }, icon("folder"), el("span", {}, p.name), p.id === c.place && icon("check"))),
    el("button", { class: "choice", type: "button", onclick: () => { box.close(); newPlace([c]); } }, icon("folder-plus"), el("span", {}, "New folder")),
    c.place && el("button", { class: "choice", type: "button", onclick: to("") }, icon("folder-output"), el("span", {}, "Remove from folder"))));
}

// ---------------------------------------------------------------- one chat

export function chatMenu(c, at) {
  const here = c.id === app.state.current;
  pop(at, { title: here ? "This chat" : c.title },
    line(c.pinned ? "pin-off" : "pin", c.pinned ? "Unpin" : "Pin", attempt(() => change(c, { pinned: !c.pinned }))),
    line("pencil", "Rename", () => askName("Rename chat", c.title, "Save", (title) => change(c, { title }))),
    line("folder-input", "Move to folder", () => moveDialog(c)),
    here && line("file-text", "Summarize now", attempt(() => app.api("POST", "chats/" + c.id + "/summarize")), { disabled: c.state !== "idle" || !app.chat.items.size }),
    line("trash", "Delete chat", attempt(() => remove(c)), { class: "warn" }));
}
export async function remove(c) {
  const keep = el("input", { type: "checkbox", role: "switch", checked: true }), users = [...app.state.chats.values()].filter((o) => o.id !== c.id && o.folders.some((f) => f.path.includes("/chats/" + c.id + "/")));
  if (!(await confirmed("Delete this chat?", "“" + c.title + "” with its messages, container and workspace is deleted." + (users.length ? " " + users.map((o) => "“" + o.title + "”").join(", ") + (users.length > 1 ? " work" : " works") + " with its files, and can't reach them after that." : "") + (c.folders.some((f) => f.changes) ? " So are the model's changes that you haven't applied." : "") + (app.state.tasks.some((t) => t.chat === c.id && ["active", "paused"].includes(t.state)) ? " Its scheduled tasks won't run any more." : ""), "Delete chat", { danger: true, extra: el("label", { class: "switch" }, el("span", {}, "Keep a copy of its archive"), keep) }))) return;
  const { kept } = await app.api("DELETE", "chats/" + c.id, { keep_archive: keep.checked });
  say(kept ? "Deleted. The archive is in " + kept : "Deleted.");
}
function row(c) {
  const waits = c.state === "waiting" || c.browser?.blocked;
  const open = el("button", { class: "open", type: "button", draggable: "true", "aria-current": c.id === app.state.current && "true", title: c.title, onclick: () => app.openChat(c.id) },
    c.pinned && icon("pin"), el("span", {}, c.title), (c.state !== "idle" || c.work.some((w) => w.kind === "agent")) && el("span", { class: "dot " + (waits ? "waiting" : "busy"), title: waits ? "Waiting for you" : c.state === "idle" ? "Its subagents are working" : "Working" }));
  open.addEventListener("dragstart", (e) => { dragged = c; e.dataTransfer.setData("text/plain", c.title); e.dataTransfer.effectAllowed = "move"; });
  open.addEventListener("dragend", settle);
  drop(open, (d) => { if (d.id !== c.id) return c.place ? move(d, c.place) : newPlace([d, c]); });
  return el("li", {}, open, act("ellipsis", "Options for " + c.title, (e) => chatMenu(app.state.chats.get(c.id) || c, e.currentTarget), { class: "more", "data-tip": "Options" }));
}
const group = (name, id = name) => el("button", { class: "sub", type: "button", "aria-expanded": String(!folded.has(id)), onclick: () => { folded.has(id) ? folded.delete(id) : folded.add(id); remember(); showChats(); } }, icon(folded.has(id) ? "chevron-right" : "chevron-down"), el("span", {}, name));

// ---------------------------------------------------------------- the list

function list() {
  const all = chats(), box = el("div", { class: "scroll" });
  if (filter) {
    const found = all.filter((c) => c.title.toLowerCase().includes(filter.toLowerCase()));
    box.append(found.length ? el("ul", {}, ...found.map(row)) : el("p", { class: "hint" }, "No matching chats"));
    return box;
  }
  if (app.state.places.length) {
    box.append(group("Folders"));
    if (!folded.has("Folders")) for (const p of app.state.places) {
      const members = all.filter((c) => c.place === p.id), open = !folded.has(p.id);
      const head = el("div", { class: "place" }, el("button", { type: "button", "aria-expanded": String(open), onclick: () => { open ? folded.add(p.id) : folded.delete(p.id); remember(); showChats(); } }, icon(open ? "folder-open" : "folder"), el("span", {}, p.name)),
        act("pencil", "Rename " + p.name, () => editPlace(p), { "data-tip": "Rename or remove" }));
      box.append(drop(head, (c) => move(c, p.id)));
      if (open) box.append(drop(members.length ? el("ul", { class: "indent" }, ...members.map(row)) : el("p", { class: "indent hint" }, "Drop chats here"), (c) => move(c, p.id)));
    }
    box.append(drop(group("Chats"), (c) => move(c, "")));
  }
  if (!folded.has("Chats") || !app.state.places.length) box.append(el("ul", {}, ...all.filter((c) => !c.place).map(row)));
  return drop(box, (c) => move(c, ""));
}

export function showChats() {
  if (nav.querySelector(".scroll:active")) { clearTimeout(again); again = setTimeout(showChats, 100); return; }
  if (dragged) { stale = true; return; } // the one you're dragging must stay on the page
  const now = app.state.chats.get(app.state.current);
  if (!nav.querySelector(".scroll")) {
    const find = el("input", { class: "field find", type: "search", placeholder: "Find a chat", "aria-label": "Find a chat", hidden: !finding, oninput: (e) => { filter = e.target.value.trim(); showChats(); },
      onkeydown: (e) => { if (e.key === "Escape") { e.preventDefault(); search(false); } else if (e.key === "Enter") { e.preventDefault(); nav.querySelector(".scroll .open")?.click(); } } });
    const search = (on = !finding) => { finding = on; find.hidden = !on; find.value = filter = ""; showChats(); if (on) find.focus(); else [...nav.querySelectorAll(".nav")].find((n) => n.textContent.startsWith("Search chats"))?.focus(); };
    nav.replaceChildren(
      el("header", {}, el("span", { class: "logo", role: "img", "aria-label": "Qubane" }), act("panel-left", "Close sidebar", () => toggleRail(false))),
      el("button", { class: "nav new", type: "button", onclick: attempt(app.newChat) }, icon("square-pen"), "New chat"),
      el("button", { class: "nav", type: "button", onclick: () => search() }, icon("search"), "Search chats"), find,
      el("button", { class: "nav planned", type: "button", onclick: () => { hideRail(); showTasks(); } }, icon("calendar-clock"), el("span", {}, "Scheduled"), el("small", {})),
      el("div", { class: "section" }, el("span", {}, "Recents"), act("folder-plus", "New folder", () => newPlace())),
      list(), el("div", { class: "getting" }),
      el("button", { class: "nav", type: "button", onclick: () => { hideRail(); allChats(); } }, icon("messages-square"), "All chats"),
      el("button", { class: "nav", type: "button", onclick: () => { hideRail(); app.showSettings(); } }, icon("settings"), "Settings"));
  } else {
    const old = nav.querySelector(".scroll"), at = old.scrollTop, buttons = (n) => [...n.querySelectorAll("button")], focused = buttons(old).indexOf(document.activeElement), fresh = list();
    old.replaceWith(fresh);
    fresh.scrollTop = at;
    if (focused >= 0) buttons(fresh)[focused]?.focus({ preventScroll: true });
  }
  nav.querySelector(".getting").replaceChildren(...app.state.getting.map((g) => g.problem // what is still being downloaded for the containers
    ? el("p", { class: "problem" }, g.problem + " ", el("button", { class: "link", type: "button", onclick: attempt(() => app.api("POST", "getting/" + g.id)) }, "Try again"))
    : el("div", {}, el("span", { class: "hint" }, g.text), el("progress", { max: 1, value: g.part, "aria-label": g.text }))));
  nav.querySelector(".planned small").textContent = app.state.tasks.filter((t) => t.state === "active").length || "";
  nav.querySelector(".new").classList.toggle("on", !!now?.unused);
}

function allChats() {
  let turn = 0;
  const field = el("input", { class: "field", type: "search", placeholder: "Search titles and messages", "aria-label": "Search titles and messages" }), results = el("div", { class: "results" });
  const box = dialog({ title: "All chats" }, el("div", { class: "inside" }, field, results));
  const show = (found = {}) => {
    const text = field.value.trim().toLowerCase(), hits = chats().filter((c) => !text || c.title.toLowerCase().includes(text) || found[c.id]);
    results.replaceChildren(...hits.map((c) => el("button", { type: "button", onclick: () => { box.close(); app.openChat(c.id); } }, el("span", {}, el("span", {}, c.title), found[c.id] && el("span", { class: "hint" }, found[c.id])), el("span", { class: "hint" }, app.state.places.find((p) => p.id === c.place)?.name || new Date(c.used * 1000).toLocaleDateString(undefined, { day: "numeric", month: "short" })))));
    if (!hits.length) results.append(el("p", { class: "hint" }, "No matching chats"));
  };
  field.addEventListener("input", () => {
    const mine = ++turn;
    show();
    setTimeout(async () => { if (mine !== turn || !field.value.trim()) return; try { const { found } = await app.api("POST", "search", { text: field.value }); if (mine === turn) show(found); } catch (e) { say(e.message); } }, 200);
  });
  field.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); results.querySelector("button")?.click(); } }); // or the button that gets the focus back is pressed as well
  show();
  field.focus();
}
