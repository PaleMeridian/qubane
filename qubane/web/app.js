import { code, el, link, markdown, rich } from "/md.js";
import { colors, math } from "/rich.js";
import { icon } from "/icons.js";
import { act, app, attempt, confirmed, dialog, encoded, line as menuLine, menuOpen, pop, Problem, say, store, tab, toggle } from "/ui.js";
import { closeApps, closePanel, leavePanel, review, showing } from "/panel.js";
import { openBrowser } from "/browser.js";
import { accessMayDiffer, blockTools, diagram, downloadAll, downloadFile, face, format, kindOf, openApp, openFile } from "/viewer.js";
import { chatMenu, hideRail, showChats, toggleRail } from "/rail.js";
import { chatInfo, dollars, filesMayDiffer, filesOpen, folderDialog, hideFiles, makeRoom, short, showFiles, stateOf, toggleFiles, usageInfo } from "/files.js";
import { showSettings } from "/settings.js";
import { company, EFFORT, effortName, effortsOf, linksPanel, modelChoices, exactName, nearest, room } from "/links.js";
import { ABOUT, levelSelect, nameOf, recentRow, shareDialog, sure } from "/share.js";
import { chatServers, permitCard } from "/servers.js";
import { chatMemory, happened, proposal, remembers, suggest } from "/library.js";
import { moment, showTasks } from "/tasks.js";
import { fileMayDiffer } from "/session.js";

Object.assign(rich, { math, colors, diagram, block: blockTools });

const $ = (id) => document.getElementById(id);

// ---------------------------------------------------------------- talking to Qubane

const from = new URLSearchParams(location.hash.slice(1));
if (from.get("key") || from.get("chat")) history.replaceState(null, "", "/");
if (/^[a-z0-9]{6,32}$/.test(from.get("chat") || "")) tab.set("chat", from.get("chat")); // you clicked a notification about it
let key = from.get("key") || store.get("qubane-key") || "";

async function api(method, path, body) {
  let r;
  try {
    r = await fetch("/api/" + path, { method, headers: { "X-Qubane-Key": key, ...(body ? { "Content-Type": "application/json" } : {}) }, body: body && JSON.stringify(body) });
  } catch { throw new Problem("Qubane isn't running. Open it from the Start menu, or in a terminal with: qubane web", 0); }
  const data = await r.json().catch(() => ({ error: "Qubane gave an answer that could not be read." }));
  if (!r.ok) throw new Problem(data.error, r.status, data.confirm);
  return data;
}

async function raw(path) { // an answer that isn't JSON, such as a picture
  const r = await fetch("/api/" + path, { headers: { "X-Qubane-Key": key } });
  if (!r.ok) throw new Problem((await r.json().catch(() => ({}))).error || "It could not be loaded.", r.status);
  return r.arrayBuffer();
}

// ---------------------------------------------------------------- what the page knows

const state = { chats: new Map(), places: [], settings: {}, tools: [], themes: [], models: [], tasks: [], skills: [], buckets: [], servers: [], seq: 0, current: null, online: null };
const chat = { id: null, items: new Map(), nodes: new Map(), seq: 0, loading: null, usage: null };
const drafts = new Map(); // text and files not sent yet, for each chat. The text also survives a reload of this tab.
function draftOf(id) {
  if (!drafts.has(id)) {
    const draft = { text: tab.get("draft-" + id) || "", files: [], lost: tab.get("files-" + id) || "" }, editing = tab.get("edit-" + id);
    if (editing) { const e = JSON.parse(editing); Object.assign(draft, { before: { text: draft.text, files: [] }, text: e.text, edit: e.edit, kept: e.kept, reloaded: true, lost: "" }); }
    drafts.set(id, draft);
  }
  return drafts.get(id);
}
function setDraft(id, text) { // while you edit an earlier message, that text is kept apart from what you were writing
  const draft = draftOf(id);
  draft.text = text;
  if (draft.edit) tab.set("edit-" + id, JSON.stringify({ edit: draft.edit, kept: draft.kept, text }));
  else { tab.set("edit-" + id, ""); tab.set("draft-" + id, text); }
  if (ui.id !== id || !ui.text) return;
  if (ui.text.value !== text) { ui.text.value = text; grow(); }
  showSend();
}
let ui = {}; // the parts of the open chat that change
// The chat you see. While another one loads, chat.id is that one already, but what you press is still meant for this one.
const seen = { get id() { return ui.id ?? chat.id; }, get items() { return chat.items; } };
const info = () => state.chats.get(ui.id ?? state.current);
Object.assign(app, { key: () => key, api, raw, picture, say, attempt, chat: seen, info, state, confirmed, makeRoom, showSettings, newChat: () => newChat(), openChat: (id) => openChat(id), filesChanged: () => { if (ui.items) showAround(); },
  took(s) { if (s.seq < state.seq) return; Object.assign(state, s, { chats: state.chats, places: state.places, seq: state.seq }); applyTheme(); showInfo(); }, // what a change of the settings gives back, unless something newer came already
  refold() { opened.clear(); closed.clear(); for (const item of chat.items.values()) if (["reasoning", "tool"].includes(item.kind)) draw(item, true); arrange(); } });

const KEPT = ["settings", "tasks", "skills", "buckets", "servers", "links", "getting"];
async function loadState() {
  const s = await api("GET", "state");
  Object.assign(state, { settings: s.settings, tools: s.tools, places: s.places, tasks: s.tasks, skills: s.skills, buckets: s.buckets, servers: s.servers, links: s.links, getting: s.getting, version: s.version, themes: s.themes, models: s.models, seq: s.seq, data: s.data, desktop: s.desktop, gpu_here: s.gpu_here, bits32_here: s.bits32_here, machine: s.machine, themes_at: s.themes_at, drawing: s.drawing, word: s.word, skew: Date.now() / 1000 - s.now });
  state.chats = new Map(s.chats.map((c) => [c.id, c]));
  for (const kind of KEPT) happened.dispatchEvent(new Event(kind));
  applyTheme();
}

function applyTheme(id = state.settings.theme) {
  const dark = matchMedia("(prefers-color-scheme: dark)").matches;
  const name = id === "auto" || !state.themes.some((t) => t.id === id) ? (dark ? "dark" : "light") : id;
  const address = "/themes/" + name + ".css";
  if ($("theme").getAttribute("href") !== address) { $("theme").onload = () => { for (const i of chat.items.values()) if (i.kind === "text") draw(i, true); }; $("theme").setAttribute("href", address); }
  store.set("qubane-theme", name);
}
if (/^[\w-]+$/.test(store.get("qubane-theme") || "")) $("theme").setAttribute("href", "/themes/" + store.get("qubane-theme") + ".css");
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => applyTheme());

// A browser keeps at most six connections open to one address, and each window needs one for as long as it's open.
// So when another window of Qubane comes to the front, those in the background let go of theirs.
let cut_off = null;
const windows = "BroadcastChannel" in window ? new BroadcastChannel("qubane") : null;
const here = () => { if (!document.hidden) windows?.postMessage("here"); };
windows?.addEventListener("message", () => { if (document.hidden) cut_off?.abort(); });
const shown = () => new Promise((done) => {
  const look = () => { if (!document.hidden) { document.removeEventListener("visibilitychange", look); done(); } };
  document.addEventListener("visibilitychange", look);
  look();
});

// Qubane has to know whether you see one of its windows: then nothing outside the page tells you about a chat.
const me = crypto.randomUUID();
let told = Promise.resolve(); // one after the other, so that the last one counts
const tellSeen = () => { const seen = !document.hidden; told = told.then(() => fetch("/api/seen", { method: "POST", keepalive: true, headers: { "X-Qubane-Key": key, "Content-Type": "application/json" }, body: JSON.stringify({ window: me, seen }) })).catch(() => {}); };
document.addEventListener("visibilitychange", tellSeen);

async function listen() {
  state.current = tab.get("chat");
  for (;;) {
    here();
    const aborter = cut_off = new AbortController();
    let quiet = null;
    const alive = () => { clearTimeout(quiet); quiet = setTimeout(() => aborter.abort("quiet"), 40000); }; // Qubane says something every 15 seconds
    try {
      alive();
      const r = await fetch("/api/events?window=" + me + "&seen=" + (document.hidden ? 0 : 1), { headers: { "X-Qubane-Key": key }, signal: aborter.signal });
      if (r.status === 401) return showLocked();
      if (!r.ok) throw new Error();
      store.set("qubane-key", key);
      tellSeen(); // again, because it may have changed while this began
      await loadState();
      setOnline(true);
      showChats();
      if (state.current) await openChat(state.current, true); else showStart();
      const reader = r.body.pipeThrough(new TextDecoderStream(), { signal: aborter.signal }).getReader();
      let rest = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        alive();
        const parts = (rest + value).split("\n\n");
        rest = parts.pop();
        for (const p of parts) if (p.startsWith("data: ")) await receive(JSON.parse(p.slice(6)));
      }
    } catch (e) { if (e instanceof Error && !(e instanceof TypeError) && !(e instanceof DOMException) && !(e instanceof Problem) && e.message) console.error(e); }
    clearTimeout(quiet);
    if (aborter.signal.aborted && aborter.signal.reason !== "quiet") { await shown(); continue; }
    setOnline(false);
    await new Promise((done) => setTimeout(done, 1500));
  }
}

async function receive(e) {
  if (e.type === "hello" || e.seq <= state.seq) return;
  if (e.seq !== state.seq + 1) { await loadState(); showChats(); if (state.current) await openChat(state.current, true); return; }
  state.seq = e.seq;
  if (e.type === "places") { state.places = e.places; return showChats(); }
  if (KEPT.includes(e.type)) {
    const before = state[e.type];
    state[e.type] = e[e.type];
    if (e.type === "settings") { // perhaps another window changed them
      applyTheme();
      if (["reasoning", "tool_calls", "group_steps"].some((k) => before[k] !== e.settings[k])) app.refold();
      showInfo();
    }
    if (e.type === "links") {
      state.models = e.models;
      Object.assign(state.settings, e.chosen);
      if (state.links.some((l) => l.connected) && document.querySelector(".empty.first")) { happened.dispatchEvent(new Event("links")); return showStart(); }
      showInfo();
    }
    happened.dispatchEvent(new Event(e.type));
    if (e.type === "tasks" || e.type === "getting") showChats(); else if (e.type === "buckets") { showFiles(); showMemory(); }
    return;
  }
  if (e.chat === chat.id && e.type !== "chat") chat.heard = Date.now();
  if (e.type === "chat") {
    const before = state.chats.get(e.chat);
    state.chats.set(e.chat, e.info);
    if (e.chat === chat.id) chat.heard = Date.now() - e.info.quiet * 1000;
    showChats();
    if (e.chat === state.current) {
      showInfo();
      if (before?.state !== e.info.state) for (const item of chat.items.values()) if (item.kind === "error" ? item.data.retry : item.kind === "notice" ? item.data.edit : item.data.state === "waiting" && item.kind === "user") draw(item);
      if (before && (before.state === "idle") !== (e.info.state === "idle")) { ui.follow = atEnd(); arrange(); toEnd(); }
    }
    if (e.chat === ui.id) accessMayDiffer();
    if (e.chat === ui.id && before && !before.offline && e.info.offline) closeApps(); // what is loaded there could still reach the internet. Opened again, it can't
    if (before && before.state !== e.info.state && (e.info.state === "waiting" || e.info.state === "idle" && !e.info.work.some((w) => w.kind === "agent"))) flag();
    if (e.chat === chat.id && before?.browser?.blocked !== e.info.browser?.blocked) for (const item of chat.items.values()) if (item.data.name === "browser" && item.data.state === "running") draw(item);
    if (e.chat === chat.id && before && !before.browser && e.info.browser) watchBrowser(); // it has just started
  } else if (e.type === "rewound") {
    if (e.chat === chat.id) await openChat(e.chat, true);
  } else if (e.type === "files") fileMayDiffer(e.chat, e.path, e.now);
  else if (e.type === "gone") {
    state.chats.delete(e.chat);
    for (const what of ["draft-", "rewrite-"]) tab.set(what + e.chat, "");
    showChats();
    if (e.chat === state.current) showStart();
  } else if (e.chat === chat.id) {
    if (chat.loading) await chat.loading;
    if (e.seq <= chat.seq) return;
    if (e.type === "item") {
      const before = chat.items.get(e.item.id)?.data.state;
      chat.items.set(e.item.id, e.item);
      draw(e.item);
      if (rewriting.has(e.item.id) && e.item.data.state !== "waiting") changeAgain(e.chat);
      if (e.item.kind === "tool" && before === "running" && e.item.data.state !== "running") { filesMayDiffer(); fileMayDiffer(e.chat); }
      // What the model shows opens by itself, unless you're looking at something else.
      if (e.item.data.name === "browser" && e.item.data.state === "running" && info()?.browser) watchBrowser();
      if (e.item.data.name === "show" && e.item.data.state === "done" && before && before !== "done") showSoon(e.item.data);
    }
    else if (e.type === "add") {
      const item = chat.items.get(e.id);
      if (item) { item.data[e.field] = (item.data[e.field] || "") + e.text; later(item); }
    } else if (e.type === "removed") { chat.items.delete(e.id); chat.nodes.get(e.id)?.remove(); chat.nodes.delete(e.id); arrange(); showHome(); if (rewriting.has(e.id)) changeAgain(e.chat); }
  }
}

function flag() { if (document.hidden) document.title = "(!) Qubane"; }
document.addEventListener("visibilitychange", () => { if (!document.hidden) { showTitle(); here(); } });
const showTitle = () => { if (!document.hidden || !document.title.startsWith("(!)")) document.title = info() ? info().title + " - Qubane" : "Qubane"; };

function setOnline(online) {
  if (state.online === online) return;
  state.online = online;
  document.querySelector(".offline")?.remove();
  if (!online) $("main").prepend(el("div", { class: "offline", role: "alert" }, "Qubane isn't running, or it's restarting. Open it from the Start menu, or in a terminal with: qubane web"));
}

// ---------------------------------------------------------------- pages other than a chat

function watchBrowser() {
  const id = chat.id, may = () => ui.id === id && info()?.browser && !showing() && innerWidth > 1080;
  setTimeout(() => { if (may()) openBrowser(true).catch(() => {}); }, 300);
}

async function newChat() {
  if (!state.links.some((l) => l.connected)) return showStart(); // there is nothing to talk to yet
  const { id } = await api("POST", "chats", { have: tab.get("unused") }); // or one that was never used
  tab.set("unused", id);
  if (!state.chats.has(id)) await loadState();
  await openChat(id);
  if (state.settings.replaced && !document.querySelector("dialog[open]")) tellReplaced();
}

function clearMain() {
  hideRail();
  closePanel();
  hideFiles();
  ui = {};
  const offline = document.querySelector(".offline");
  $("main").replaceChildren(...(offline ? [offline] : []));
}
const railButton = () => act("panel-left", "Open sidebar", () => toggleRail(true), { class: "rail-open" });

function showLocked() {
  $("chats").replaceChildren();
  clearMain();
  $("main").append(el("div", { class: "empty" }, el("h1", {}, "This page needs its key"), el("p", {}, "Open Qubane from the Start menu again, or run in a terminal: qubane web")));
}

function showStart() {
  state.current = chat.id = null;
  tab.set("chat", "");
  clearMain();
  showChats();
  showTitle();
  if (state.links.some((l) => l.connected)) return attempt(async () => { await newChat(); goodToKnow(); })();
  $("main").append(el("div", { class: "top" }, railButton()), el("div", { class: "empty first" }, el("h1", {}, "Connect a model"), el("p", {}, "One is enough. You can add others later in Settings, and choose for each chat."), linksPanel()));
}

// A model in your settings isn't offered any more, and a newer one took its place.
function tellReplaced() {
  const seen = () => api("PATCH", "settings", { replaced: "" }).then(app.took);
  const box = dialog({ title: "Newer model", cls: "small" }, el("div", { class: "inside" },
    el("p", {}, state.settings.replaced), el("p", { class: "hint" }, "Chats you already have keep their model until you choose another one."),
    el("div", { class: "buttons" }, el("button", { class: "button", type: "button", onclick: attempt(async () => { await seen(); box.close(); showSettings("Chat defaults"); }) }, "Open Settings"),
      el("button", { class: "button main", type: "button", onclick: attempt(async () => { await seen(); box.close(); }) }, "OK"))));
  box.querySelector(".main").focus();
}

// Once, at the first start: the one thing that would come as a surprise.
function goodToKnow() {
  const days = state.settings.expire_days;
  if (store.get("qubane-told") || !days || [...state.chats.values()].some((c) => c.tokens)) return;
  store.set("qubane-told", "1");
  const field = el("input", { class: "field told-days", type: "number", min: "0", max: "3650", step: "1", required: true, value: days, "aria-label": "Days", onkeydown: (e) => { if (e.key === "Enter") box.querySelector(".main").click(); } });
  const box = dialog({ title: "Good to know", cls: "small" }, el("div", { class: "inside" },
    el("p", {}, "When a chat isn't used for", field, "days, the files in its workspace are deleted. Pinned chats keep them. Messages, archives and your own folders always stay."),
    el("p", { class: "hint" }, "0 means never. You find this again in Settings, under Limits."),
    el("div", { class: "buttons" }, el("button", { class: "button main", type: "button", onclick: attempt(async () => {
      if (!field.reportValidity()) return;
      if (Number(field.value) !== days) app.took(await api("PATCH", "settings", { expire_days: Number(field.value) }));
      box.close();
    }) }, "OK"))));
  box.querySelector(".main").focus();
}

// ---------------------------------------------------------------- a chat

async function openChat(id, again = false) {
  const same = again && ui.id === id && ui.items?.isConnected, before = ui.id;
  state.current = id;
  tab.set("chat", id);
  chat.id = id;
  const load = api("GET", "chats/" + id);
  chat.loading = load.then((s) => {
    if (chat.id !== id) return;
    chat.seq = s.seq;
    chat.items = new Map(s.items.map((i) => [i.id, i]));
    if (s.seq >= state.seq || !state.chats.has(id)) state.chats.set(id, s.chat); // or it changed while this was on its way
    chat.heard = Date.now() - s.chat.quiet * 1000;
  }).catch(() => {});
  try { await load; } catch (e) {
    say(e.message);
    if (e.status === 400) showStart();
    else if (before && before !== id && chat.id === id) { state.current = chat.id = before; tab.set("chat", before); showChats(); openChat(before, true).catch(() => {}); } // what you see stays what you're in
    return;
  }
  await chat.loading;
  chat.loading = null;
  if (chat.id !== id) return;
  const end = !same || atEnd(), place = same && ui.thread.scrollTop;
  const draft = draftOf(id);
  if (draft.reloaded) { draft.reloaded = false; draft.files = (chat.items.get(draft.edit)?.data.images || []).map(asFile); }
  if (draft.edit && !chat.items.has(draft.edit)) {
    const text = [draft.text, draft.before?.text].filter((t) => t?.trim()).join("\n\n");
    Object.assign(draft, { edit: null, kept: [], files: [...draft.files, ...(draft.before?.files || [])] });
    setDraft(id, text);
    say("The message you were editing isn't there any more. What you wrote is sent as a new one.");
    if (same) showAttached();
  }
  if (!same) buildChat();
  if (draft.lost) { say("Attach these again: " + draft.lost); draft.lost = ""; tab.set("files-" + id, ""); }
  showChats();
  showInfo();
  const had = same ? new Map(chat.nodes) : new Map(), typing = document.activeElement;
  chat.nodes.clear();
  groups.clear();
  changeAgain(id);
  for (const item of chat.items.values()) { // a question or a message that you're writing in stays as it is
    const old = had.get(item.id), stays = item.data.state === "waiting" && old?.dataset.state === "waiting" && old.querySelector(".ask, .rewrite");
    chat.nodes.set(item.id, stays ? old : make(item));
    if (item.data.held && !rewriting.has(item.id) && item.data.state === "waiting") navigator.locks?.request("message-" + item.id, { ifAvailable: true }, (free) => free && api("POST", "chats/" + id + "/waiting/" + item.id, { held: false }).catch(() => {})); // its window was closed while you wrote in it
  }
  ui.items.replaceChildren();
  arrange();
  if (ui.items.contains(typing)) typing.focus({ preventScroll: true }); // it was taken out for a moment
  showHome();
  if (end) toEnd(true); else ui.thread.scrollTop = place;
  if (!same) ui.text.focus();
}

function buildChat() {
  clearMain();
  const id = chat.id, draft = draftOf(id), parent = info()?.parent;
  ui = {
    id,
    title: parent ? el("span", { class: "title" }) : el("button", { class: "title", type: "button", "aria-label": "Options for this chat", "aria-haspopup": "true", onclick: (e) => chatMenu(info(), e.currentTarget) }, el("strong", {}), icon("chevron-down")),
    meter: el("button", { class: "meter", type: "button", "data-tip": "Context usage", onclick: (e) => usageInfo(e.currentTarget) }),
    browser: act("globe", "Watch its browser", attempt(() => openBrowser())),
    files: act("panel-right", "Show files", () => toggleFiles()),
    memory: !parent && act("brain", "Connect memory", () => chatMemory(), { class: "remembers" }),
    items: el("div", { class: "items" }),
    busy: el("p", { class: "thinking", hidden: true }),
    chips: el("div", { class: "chips", hidden: true }),
    text: el("textarea", { rows: "1", placeholder: "Write a message", "aria-label": "Message", value: draft.text }),
    attached: el("div", { class: "attached", hidden: true }),
    editing: el("p", { class: "editing", hidden: true }, el("span", {}, "Editing an earlier message. Sending it replaces that one and everything after it. What the model changed stays: files, memory and scheduled tasks."), el("button", { class: "link", type: "button", onclick: () => endEdit(true) }, "Cancel")),
    persistent: el("button", { class: "persistent", type: "button", "data-tip": "Persistent mode: the model doesn't stop until the task is done or it needs you",
      onclick: attempt(() => api("PATCH", "chats/" + id, { persistent: !info().persistent })) }, icon("infinity"), el("span", {}, "Persistent")),
    model: el("button", { class: "model", type: "button", "aria-haspopup": "true", onclick: (e) => pickModel(e.currentTarget) }),
    tools: act("sliders-horizontal", "Tools", (e) => pickTools(e.currentTarget), { class: "tools", "aria-haspopup": "true" }),
    send: el("button", { class: "icon send", type: "submit", "aria-label": "Send", "data-tip": "Send" }, icon("arrow-up")),
    stop: act("square", "Stop", attempt(async () => { await api("POST", "chats/" + id + "/stop"); ui.text.focus(); }), { class: "stop" }),
    latest: act("arrow-down", "Go to the newest message", () => toEnd(true), { class: "latest", hidden: true }),
  };
  const picker = el("input", { type: "file", multiple: true, hidden: true, onchange: () => { attach([...picker.files]); picker.value = ""; } });
  const plus = act("plus", "Attach files or share a folder", (e) => pop(e.currentTarget, { title: "Add to chat", near: ui.bar, up: !atHome() }, menuLine("paperclip", "Attach files", () => picker.click()), menuLine("folder-plus", "Share a folder", () => folderDialog()),
    state.skills.some((s) => s.auto !== "off") && menuLine("book-open", "Use a skill", () => ui.skills()), menuLine("brain", "Connect memory", () => chatMemory())), { class: "plus" });
  ui.thread = el("div", { class: "thread", tabindex: "-1", onscroll: () => { const size = ui.thread.clientWidth + "x" + ui.thread.clientHeight; if (size !== ui.size) { ui.size = size; if (ui.ended) return toEnd(true); } const y = ui.thread.scrollTop, gap = ui.thread.scrollHeight - y - ui.thread.clientHeight; if (gap < 2) ui.left = false; else if (y < ui.was && ui.thread.scrollHeight >= ui.tall) ui.left = true; ui.was = y; ui.tall = ui.thread.scrollHeight; ui.latest.hidden = atEnd(); ui.ended = atEnd(); } }, ui.items, ui.busy);
  ui.bar = el("div", { class: "bar" }, plus, picker, ui.text, ui.persistent, ui.model, ui.tools, ui.stop, ui.send);
  ui.composer = el("form", { class: "composer", onsubmit: (e) => { e.preventDefault(); attempt(send)(); }, ondragover: (e) => { if (e.dataTransfer.types.includes("Files")) { e.preventDefault(); ui.composer.classList.add("over"); } }, ondragleave: () => ui.composer.classList.remove("over"),
    ondrop: (e) => { if (!e.dataTransfer.files.length) return; e.preventDefault(); ui.composer.classList.remove("over"); attach([...e.dataTransfer.files]); } },
    ui.editing, ui.attached, ui.bar);
  if (!parent) ui.skills = suggest(ui.text, ui.bar);
  ui.bar.addEventListener("pointerdown", (e) => { if (e.target === ui.bar) { e.preventDefault(); ui.text.focus(); } });
  ui.text.addEventListener("input", () => { setDraft(id, ui.text.value); grow(); });
  // Excel and Word offer a picture of the text as well: then the text is what's meant.
  ui.text.addEventListener("paste", (e) => { const files = [...e.clipboardData.files]; if (files.length && !e.clipboardData.getData("text/plain").trim()) { e.preventDefault(); attach(files); } });
  ui.text.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); ui.composer.requestSubmit(); } else if (e.key === "Escape" && draft.edit) { e.preventDefault(); endEdit(true); } });
  const above = () => state.chats.get(parent)?.title || "the chat";
  const bottom = parent ? el("div", { class: "bottom" }, ui.latest, el("p", { class: "of" }, "This is a subagent. ", el("button", { class: "link", type: "button", onclick: () => openChat(parent) }, "Back to " + above()), " ", ui.halt = el("button", { class: "link", type: "button", hidden: true, onclick: attempt(() => api("POST", "chats/" + id + "/stop")) }, "Stop it")))
    : el("div", { class: "bottom" }, ui.latest, el("h1", {}, "What are we working on?"), ui.work = el("ul", { class: "work", hidden: true, "aria-label": "Running in the background" }), ui.chips, ui.composer);
  $("main").append(el("div", { class: "top" }, railButton(), parent && act("arrow-left", "Back to " + above(), () => openChat(parent)), ui.title, el("span", { class: "space" }), ui.meter, ui.browser, ui.memory, !parent && act("info", "Chat information", (e) => chatInfo(e.currentTarget)), !parent && ui.files), ui.thread, bottom);
  showAttached();
  makeRoom();
  let wide = 0;
  let below = ui.thread; // it stays at the end when something opens beside or above it
  new ResizeObserver(() => { if (below !== ui.thread) return; ui.size = below.clientWidth + "x" + below.clientHeight; if (ui.ended) toEnd(true); }).observe(ui.thread);
  new ResizeObserver(() => { if (ui.text?.isConnected && ui.text.offsetWidth !== wide) { wide = ui.text.offsetWidth; grow(); } }).observe(ui.text);
}

// Before the first message, the message box stands in the middle of the page.
const atHome = () => !!ui.items && !chat.items.size && !info()?.parent;
function showHome() {
  $("main").classList.toggle("home", atHome());
  if (ui.items) ui.title.hidden = atHome();
}

function pickModel(at) {
  const c = info(), effort = el("select", { class: "field", "aria-label": "Effort", onchange: attempt((e) => api("PATCH", "chats/" + c.id, { effort: e.target.value })) });
  const levels = (id, now) => effort.replaceChildren(...effortsOf(id).map((v) => el("option", { value: v, selected: v === now }, EFFORT[v])));
  levels(c.model, nearest(c.model, c.effort));
  const box = pop(at, { title: "Model and effort", near: ui.bar, up: !atHome(), end: true },
    el("select", { class: "field", "aria-label": "Model", onchange: attempt(async (e) => { const model = e.target.value, best = nearest(model, info().effort); await api("PATCH", "chats/" + c.id, { model, effort: best }); levels(model, best); }) }, ...modelChoices(c.model)), effort,
    menuLine(null, "Done", () => ui.text.focus()));
  box?.querySelector("select").focus();
}
let switching = Promise.resolve(); // one after the other, each with what is chosen by then
function pickTools(at) {
  const c = info(), boxes = new Map(); // the switch of each tool
  pop(at, { title: "Tools for this chat", near: ui.bar, up: !atHome(), end: true }, toggle("Internet", !c.offline, attempt(async (e) => {
    const box = e.target;
    box.disabled = true;
    try { await api("PATCH", "chats/" + c.id, { offline: !box.checked }); } catch (error) { box.checked = !info().offline; throw error; } finally { box.disabled = false; }
  }), "Off: nothing in this chat's container gets to the internet, not its programs, its browser or its web apps. Your messages and what the model reads still go to " + company(c) + ", because that's how it answers."), state.gpu_here && toggle("Graphics card", c.gpu, attempt(async (e) => {
    const box = e.target;
    box.disabled = true; // the packages may have to be saved first
    try { await api("PATCH", "chats/" + c.id, { gpu: box.checked }); } catch (error) { box.checked = !box.checked; throw error; } finally { box.disabled = false; }
  }), "Lets programs in this chat's container use the PC's graphics card. Changing it restarts the container: files and packages stay, running programs stop."), ...chatServers(c), state.servers.length > 0 && el("hr"), state.servers.length > 0 && el("strong", { class: "heading" }, "Tools"), ...state.tools.map((t) => {
    const line = toggle(t.label, !c.tools_off.includes(t.name), attempt(() => (switching = switching.catch(() => {}).then(() =>
      api("PATCH", "chats/" + c.id, { tools_off: [...c.tools_off.filter((n) => !boxes.has(n)), ...[...boxes].filter(([, box]) => !box.checked).map(([n]) => n)] })))), t.about);
    boxes.set(t.name, line.querySelector("input"));
    return line;
  }));
}

// Newer models give their thoughts all at once when they're done with them, so this shows that something is going on.
function showBusy() {
  if (!ui.busy) return;
  ui.latest.hidden = atEnd(); // folding something can bring the end into view without any scrolling
  const writing = [...chat.items.values()].some((i) => i.data.state === "writing");
  const busy = info()?.state === "thinking" && !writing;
  ui.busy.hidden = !busy;
  if (!busy) return;
  const s = Math.floor((Date.now() - chat.heard) / 1000), text = "Thinking" + (s >= 2 ? ", " + seconds(s) : "");
  if (ui.busy.textContent !== text) { const end = atEnd(); ui.busy.textContent = text; if (end) toEnd(true); }
}
setInterval(showBusy, 500);

const grow = () => {
  const end = ui.ended; ui.bar.classList.remove("tall"); ui.text.style.height = "auto"; ui.bar.classList.toggle("tall", ui.text.scrollHeight > 45); ui.text.style.height = ui.text.scrollHeight + "px"; if (end) toEnd(true); };
const atEnd = () => !ui.left && ui.thread.scrollHeight - ui.thread.scrollTop - ui.thread.clientHeight < 60;
const toEnd = (always) => { if (always) ui.left = false; if (always || ui.follow) { ui.ended = true; ui.thread.scrollTop = ui.thread.scrollHeight; ui.was = ui.thread.scrollTop; ui.tall = ui.thread.scrollHeight; } }; // else getting shorter and longer at once looks like you scrolled up

function attach(files) {
  const draft = draftOf(ui.id);
  const total = [...draft.files, ...files].reduce((n, f) => n + f.size, 0);
  if (total > 40 * 1048576) return say("Files can be up to 40 MB together. Share a folder for larger ones.");
  draft.files.push(...files);
  showAttached();
}
const PICTURE = /^image\/(png|jpeg|gif|webp)$/;
const previews = new WeakMap(); // an address for each picture that isn't sent yet
function preview(file) {
  if (!previews.has(file)) previews.set(file, URL.createObjectURL(file));
  return previews.get(file);
}
function picture(src, name) { // a small one that opens large
  return el("button", { class: "picture", type: "button", "aria-label": "Enlarge " + name, onclick: () => {
    const large = el("img", { src, alt: name });
    const box = dialog({ cls: "viewer" }, large, act("x", "Close", () => box.close(), { class: "close" }));
    box.setAttribute("aria-label", name);
    box.addEventListener("click", (e) => { if (e.target !== large) box.close(); else box.classList.toggle("actual"); });
  } }, el("img", { src, alt: name }));
}
function showAttached() {
  const draft = draftOf(ui.id);
  ui.editing.hidden = !draft.edit;
  tab.set("files-" + ui.id, (draft.edit ? draft.before.files : draft.files).map((f) => f.name || "picture.png").join(", ")); // only the names survive a reload
  ui.attached.hidden = !draft.files.length && !draft.kept?.length;
  ui.attached.replaceChildren(...(draft.kept || []).map((path) => el("span", { class: "chip" }, icon("file"), path.split("/").pop(), act("x", "Remove from the message. The file stays in the workspace", () => { draft.kept.splice(draft.kept.indexOf(path), 1); setDraft(ui.id, draft.text); showAttached(); }, { "aria-label": "Remove " + path }))), ...draft.files.map((f) => {
    const name = f.name || "Picture", shown = PICTURE.test(f.type);
    return el("span", { class: shown ? "pic" : "chip" }, shown ? picture(preview(f), name) : [icon("file"), name], act("x", "Remove " + name, () => { draft.files.splice(draft.files.indexOf(f), 1); showAttached(); }));
  }));
  showSend();
}

function showSend() { // there's only something to press when there is something to send
  const { text, files, kept = [] } = draftOf(ui.id);
  if (ui.send) ui.send.hidden = !text.trim() && !files.length && !kept.length;
}

const sending = new Map(); // the messages on their way, for each chat: one after the other, in the order you sent them
const joined = (...texts) => texts.filter((t) => t?.trim()).join("\n\n");
addEventListener("pagehide", () => { for (const [id, line] of sending) if (line.length > 1) tab.set("draft-" + id, joined(...line.slice(1).map((m) => m.text), tab.get("draft-" + id))); }); // those whose turn hasn't come
async function send() {
  const id = ui.id, draft = draftOf(id), { text, files, edit, kept = [] } = draft, one = { text, files }, ahead = sending.get(id);
  if (ahead && edit || !text.trim() && !files.length && !kept.length) return;
  const before = edit && draft.before;
  Object.assign(draft, { files: before?.files || [], edit: null, kept: [] });
  setDraft(id, before?.text || ""); // out of the box at once, so what's typed next isn't lost
  showAttached();
  if (ahead) return void ahead.push(one);
  const line = [one], slowly = setTimeout(() => { if (ui.id === id) ui.send.classList.add("sending"); }, 400);
  sending.set(id, line);
  try {
    for (; line.length; line.shift()) {
      const { text, files } = line[0];
      await api("POST", "chats/" + id + "/send", { text, ...(edit && line[0] === one ? { edit, kept } : {}), files: await Promise.all(files.map(async (f) => ({ name: f.name || "picture.png", data: await encoded(f) }))) });
      if (ui.id === id) { toEnd(true); if (files.length) filesMayDiffer(); }
    }
  } catch (e) { // what wasn't sent comes back, in the same order
    const back = line.filter((m) => !edit || m !== one), all = joined(...back.map((m) => m.text), draft.text), attached = [...back.flatMap((m) => m.files), ...draft.files];
    if (edit && line[0] === one) { tab.set("draft-" + id, all); Object.assign(draft, { edit, kept, files, before: { text: all, files: attached } }); setDraft(id, text); }
    else { setDraft(id, all); draft.files = attached; }
    if (ui.id === id) showAttached();
    throw e;
  } finally {
    sending.delete(id);
    clearTimeout(slowly);
    if (ui.id === id) ui.send?.classList.remove("sending");
  }
}

function showInfo() {
  const c = info();
  if (!c || !ui.items) return;
  (ui.title.querySelector("strong") || ui.title).textContent = c.title;
  showTitle();
  showHome();
  const share = Math.min(100, c.tokens / room(c) * 100), ring = el("span", { class: "ring" });
  ring.style.background = "conic-gradient(var(--accent) " + share + "%, var(--line) 0)";
  ui.meter.replaceChildren(ring, el("span", {}, short(c.tokens) + (c.cost ? " · " + dollars(c.cost) : "")));
  ui.meter.setAttribute("aria-label", "Context: " + short(c.tokens) + " tokens, " + Math.round(share) + "% full");
  ui.model.replaceChildren(exactName(c.model), el("span", {}, effortName(nearest(c.model, c.effort))));
  ui.persistent.setAttribute("aria-pressed", c.persistent);
  ui.persistent.setAttribute("aria-label", c.persistent ? "Persistent mode is on" : "Persistent mode");
  const busy = c.state !== "idle";
  if (ui.halt) ui.halt.hidden = !busy;
  if (ui.work && ui.work.dataset.now !== JSON.stringify(c.work)) {
    ui.work.dataset.now = JSON.stringify(c.work);
    ui.work.hidden = !c.work.length;
    const stop = (path) => attempt(() => api("POST", "chats/" + c.id + path));
    ui.work.replaceChildren(...c.work.map((w) => el("li", {}, icon(w.kind === "agent" ? "bot" : "square-terminal"), w.kind === "agent" ? el("button", { class: "link title", type: "button", onclick: () => openChat(w.id) }, w.title) : el("code", { class: "title", title: w.title }, w.title),
      w.began ? counting(w.began) : el("span", { class: "how" }, w.state === "waiting" ? "waits for its turn" : "is starting"), el("button", { class: "link", type: "button", "aria-label": "Stop " + w.title, onclick: stop("/work/" + w.id) }, "Stop"))),
    ...(c.work.length > 2 ? [el("li", {}, el("span", { class: "title" }), el("button", { class: "link", type: "button", onclick: stop("/stop-agents") }, "Stop all"))] : []));
  }
  ui.stop.hidden = !busy;
  ui.stop.disabled = c.state === "stopping";
  ui.stop.classList.toggle("stopping", c.state === "stopping");
  ui.text.placeholder = busy && !(c.state === "waiting" && [...chat.items.values()].some((i) => i.data.name === "ask_user" && i.data.state === "waiting")) ? (state.settings.messages === "turn" ? "Sent when its turn is over" : "Sent after the current step") : "Write a message";
  showAround();
  showBusy();
  showFiles();
  showMemory();
}
function showMemory() { // the brain at the top: is anything remembered here, and what?
  const c = info();
  if (!c || !ui.memory) return;
  const [look, text] = remembers(c), name = look ? "brain-filled" : "brain";
  if (ui.memory.dataset.look !== name) { ui.memory.dataset.look = name; ui.memory.replaceChildren(icon(name)); }
  ui.memory.classList.toggle("own", look === "own");
  ui.memory.setAttribute("aria-label", text); ui.memory.dataset.tip = text;
}
function showAround() { // what the files panel would say, when it's closed, and what waits for you
  const c = info(), open = filesOpen();
  if (!c) return;
  ui.files.dataset.tip = open ? "Hide files" : "Show files";
  ui.files.setAttribute("aria-label", ui.files.dataset.tip);
  ui.browser.hidden = !c.browser;
  ui.browser.classList.toggle("yours", !!c.browser?.human);
  ui.browser.dataset.tip = !c.browser?.human ? "Watch its browser" : c.browser.blocked ? "You have control of the browser, and the model waits for it" : "You have control of the browser";
  ui.browser.setAttribute("aria-label", ui.browser.dataset.tip);
  const told = c.folders.filter((f) => f.gone || f.changes || !open);
  ui.chips.hidden = !told.length;
  ui.chips.replaceChildren(...told.map((f) => el("button", { class: "chip" + (f.gone || f.level === "write" ? " careful" : ""), type: "button", title: f.path, onclick: f.changes && !f.gone ? attempt(() => review(f)) : () => folderDialog(f) },
    icon(f.changes && !f.gone ? "git-compare" : "folder"), f.path.split(/[\\/]/).filter(Boolean).pop() + ", " + stateOf(f).toLowerCase())));
}

// ---------------------------------------------------------------- one thing in the conversation

const slow = new Set();
let timer = null;
function later(item) { // while text streams in, draw at most every 80 ms
  slow.add(item);
  timer ??= setTimeout(() => { timer = null; const items = [...slow]; slow.clear(); for (const i of items) if (chat.items.get(i.id) === i) draw(i); }, 80);
}

const opened = new Set(), closed = new Set(), whole = new Set(); // what you unfolded or folded, and long output shown in full
function fold(item, setting, head, inside, cls = "") {
  const open = opened.has(item.id) || (!closed.has(item.id) && state.settings[setting] === "open");
  return el("details", { open, class: cls, ontoggle: (e) => { if (e.isTrusted) ui.ended = atEnd(); (e.target.open ? opened : closed).add(item.id); (e.target.open ? closed : opened).delete(item.id); } },
    el("summary", {}, head, icon("chevron-right")), inside);
}
function make(item) {
  const draws = { user: drawUser, text: drawText, reasoning: drawReasoning, tool: drawTool, error: drawError, notice: drawNotice, summary: drawSummary }[item.kind];
  const node = el("div", { class: "item " + (item.data.task ? "tool planned" : item.kind) }, ...[draws ? draws(item, item.data) : ""].flat());
  if (item.kind === "user" && item.data.state === "waiting") node.classList.add("waits");
  node.dataset.state = item.data.state || "";
  node.dataset.agent = item.data.agent || "";
  return node;
}

// ---- where everything stands. With the setting for it, steps that follow each other share one line that unfolds.
const groups = new Map(); // the line for each group, by the id of its first step
const isStep = (item) => item.kind === "reasoning" || (item.kind === "tool" && item.data.state !== "waiting" && item.data.name !== "ask_user" && !item.data.proposed && !atWork(item.data));
function place(parent, nodes) { // moves only what isn't in its place yet
  let at = parent.firstChild;
  for (const node of nodes) { if (node === at) at = at.nextSibling; else parent.insertBefore(node, at); }
  while (at) { const next = at.nextSibling; at.remove(); at = next; }
}
function arrange() {
  if (!ui.items) return;
  const rows = [], waits = [];
  let run = [], last = null;
  const ends = () => { if (last) chat.nodes.get(last.id)?.classList.add("ends"); last = null; }; // the last text of a turn is what you'd copy
  for (const item of chat.items.values()) {
    if (item.kind === "user") { if (item.data.state !== "waiting") ends(); } else if (item.kind === "text") { chat.nodes.get(item.id)?.classList.remove("ends"); last = item; }
  }
  if (info()?.state === "idle") ends();
  const flush = () => { rows.push(...(run.length > 1 ? [group(run)] : run.map((i) => chat.nodes.get(i.id)))); run = []; };
  for (const item of chat.items.values()) {
    if (state.settings.group_steps && isStep(item)) { run.push(item); continue; }
    flush();
    const node = chat.nodes.get(item.id);
    if (node) (node.classList.contains("waits") ? waits : rows).push(node);
  }
  flush();
  place(ui.items, withCards(rows).concat(waits));
}
// What the model has shown in a turn comes again below its reply, to open or save it.
function withCards(rows) {
  const turns = [], out = [], idle = info()?.state === "idle";
  let turn = null;
  for (const item of chat.items.values()) {
    if (item.kind === "user") { if (item.data.state !== "waiting") turns.push(turn = { id: item.id, node: chat.nodes.get(item.id), shown: new Map() }); continue; }
    if (!turn) turns.push(turn = { id: 0, node: null, shown: new Map() });
    const d = item.data;
    if (d.name === "show" && d.state === "done" && (d.path || d.port)) { const key = d.path || "port " + d.port; turn.shown.delete(key); turn.shown.set(key, { path: d.path, port: d.port, title: d.input?.title }); }
  }
  let at = 0;
  const end = () => { const t = turns[at++]; if (t?.shown.size && (idle || at < turns.length)) out.push(cards(t.id, [...t.shown.values()])); };
  if (turns[0] && !turns[0].node) at = 0; else at = -1;
  for (const row of rows) {
    if (row && turns[at + 1]?.node === row) { if (at >= 0) end(); else at = 0; }
    out.push(row);
  }
  if (at >= 0) end();
  return out;
}
const cardSets = new Map(); // drawn once, so that they stay as they are when something else changes
function cards(turn, list) {
  const key = ui.id + " " + turn, now = JSON.stringify(list), cid = ui.id, had = cardSets.get(key);
  if (had?.now === now) return had.node;
  const card = ({ path, port, title }) => {
    const file = path?.split("/").pop(), [image, what] = port ? ["globe", "App"] : face(path), name = title || file || "App on port " + port;
    return el("li", { class: "card" }, el("button", { class: "card-open", type: "button", title: path || "", onclick: attempt(() => (port ? openApp(port, title) : openFile(path, title))) }, el("span", { class: "tile" }, icon(image)), el("span", {}, el("strong", {}, name), el("span", { class: "hint" }, what + " · " + (port ? "Port " + port : format(path) || "TXT")))),
      path && act("download", "Download " + file, attempt(() => downloadFile(cid, path))));
  };
  const files = list.filter((s) => s.path).map((s) => s.path);
  const node = el("div", { class: "item cards" }, el("ul", {}, ...list.map(card)), files.length > 1 && el("button", { class: "button small", type: "button", onclick: attempt(async (e) => { const b = e.currentTarget; b.disabled = true; try { await downloadAll(cid, files, info()?.title || "Files"); } finally { b.disabled = false; } }) }, icon("download"), "Download all"));
  cardSets.set(key, { now, node });
  return node;
}
const DID = { browser: () => "used the browser", shell: (n) => (n === 1 ? "ran a command" : "ran " + n + " commands"), read: (n) => (n === 1 ? "read a file" : "read " + n + " files"), write: (n) => (n === 1 ? "wrote a file" : "wrote " + n + " files"), edit: (n) => (n === 1 ? "changed a file" : "changed " + n + " files"),
  webfetch: (n) => (n === 1 ? "fetched a page" : "fetched " + n + " pages"), websearch: () => "searched the web", request_folder: () => "asked for a folder", ask_user: () => "asked you something", install_packages: () => "installed packages", show: () => "showed something", spawn_agent: (n) => (n === 1 ? "used a subagent" : "used " + n + " subagents"), background: () => "looked after its background work", finish: () => "finished", schedule: (n) => (n === 1 ? "scheduled a task" : "worked on its scheduled tasks"), skill: (n) => (n === 1 ? "used a skill" : "used " + n + " skills"), memory: () => "changed its memory", mcp: () => "used an MCP server" };
let opening = Promise.resolve();
function showSoon(d) { // one after the other, so that with several the last one stays
  const id = chat.id;
  opening = opening.then(async () => {
    if (ui.id !== id || innerWidth <= 1080) return;
    const other = showing(), at = document.activeElement, busy = at?.closest("#view") && at.matches("input, textarea, iframe, [contenteditable=true]") || other === "terminal" || other.startsWith("review-") || other === "browser" && info()?.browser?.human;
    await (d.port ? openApp(d.port, d.input?.title, busy) : openFile(d.path, d.input?.title, busy)); // a tab of its own, behind what you're busy with
  }).catch((e) => say((d.input?.title || d.path || "The app on port " + d.port) + " couldn't be shown: " + e.message));
}
const DOING = { shell: "Running a command", read: "Reading a file", write: "Writing a file", edit: "Changing a file", webfetch: "Fetching a page", websearch: "Searching the web", browser: "Using the browser", install_packages: "Installing packages", background: "Waiting for background work", skill: "Starting a skill", reasoning: "Thinking" };
function summary(items) { // "Used the browser, ran 2 commands"
  const seen = new Map();
  for (const { kind, data: d } of items) if (kind === "tool") {
    if (!seen.has(d.name)) seen.set(d.name, new Set());
    seen.get(d.name).add(["read", "write", "edit"].includes(d.name) && d.input?.path || seen.get(d.name).size); // one file counts once
  }
  const parts = [...seen].map(([name, all]) => DID[name]?.(all.size) || "used " + name);
  const text = (parts.length > 4 ? [...parts.slice(0, 3), "and more"] : parts).join(", ") || "thought";
  return text[0].toUpperCase() + text.slice(1);
}
function group(items) {
  const key = "group-" + items[0].id, last = items[items.length - 1].data;
  let g = groups.get(key);
  if (!g) {
    g = { head: el("span", { class: "line" }), inside: el("div", { class: "steps" }) };
    g.node = el("div", { class: "item tool group" }, el("details", { open: opened.has(key), ontoggle: (e) => { if (e.target === e.currentTarget) opened[e.target.open ? "add" : "delete"](key); } }, el("summary", {}, g.head, icon("chevron-right")), g.inside));
    groups.set(key, g);
  }
  const failed = items.filter((i) => i.data.state === "failed" || i.data.timed_out || i.data.exit_code > 0).length, busy = ["writing", "running"].includes(last.state);
  const first = items.find((i) => i.kind === "tool")?.data.name;
  const at = (i) => i.data.started || i.created, from = at(items[0]), took = at(items[items.length - 1]) + (last.seconds || 0) - from;
  // What it's doing now is said once that takes longer than a moment, so quick steps don't make the line flicker.
  const now = busy && items.find((i) => ["writing", "running"].includes(i.data.state) && i.data.started), wait = now ? 2 - (Date.now() / 1000 - state.skew - now.data.started) : 0;
  const doing = now && wait <= 0 ? DOING[now.kind === "tool" ? now.data.name : now.kind] : "", what = doing || summary(items);
  clearTimeout(g.later);
  if (wait > 0) g.later = setTimeout(() => chat?.nodes.has(now.id) && group(items), wait * 1000 + 50);
  const text = what + items.length + failed + busy + (busy ? doing ? now.data.started : from : Math.round(took));
  if (g.text !== text) {
    g.text = text;
    g.head.replaceChildren(...[icon(first ? IMAGES[first] || "settings" : "lightbulb"), el("span", { class: "what" }, el("b", {}, what)), busy ? counting(doing ? now.data.started : from) : took >= 1 && el("span", { class: "how" }, "ran for " + seconds(took)), el("span", { class: "how" }, items.length + " steps"), ...(failed ? [el("span", { class: "how failed" }, failed + " failed")] : []), ...(busy ? [el("span", { class: "dot busy", title: "Working" })] : [])].filter(Boolean));
  }
  place(g.inside, items.map((i) => chat.nodes.get(i.id)).filter(Boolean));
  return g.node;
}
function marked(node) { // is text in it selected, maybe to be copied?
  const s = getSelection();
  return !!s && !s.isCollapsed && s.containsNode(node, true);
}
function draw(item, always = false) {
  if (!ui.items) return;
  const old = chat.nodes.get(item.id);
  if (old && item.kind === "tool" && item.data.state === "waiting" && old.querySelector(".ask")) return; // don't disturb an answer being given
  if (old && old.querySelector(".rewrite") && item.data.state === "waiting") return; // you're writing in it
  if (old && !always && (marked(old) || old.matches(":active"))) return later(item);
  ui.follow = atEnd();
  const node = make(item);
  chat.nodes.set(item.id, node);
  if (old?.isConnected) {
    const at = [...old.querySelectorAll("pre, .table")].map((n) => [n.scrollLeft, n.scrollTop]);
    old.replaceWith(node);
    node.querySelectorAll("pre, .table").forEach((n, i) => { if (at[i]) [n.scrollLeft, n.scrollTop] = at[i]; });
  }
  if (old?.classList.contains("ends")) node.classList.add("ends");
  if (!old || old.dataset.state !== node.dataset.state || old.dataset.agent !== node.dataset.agent) arrange();
  if (!old) showHome();
  toEnd();
}

const asFile = (i) => new File([Uint8Array.from(atob(i.data), (c) => c.charCodeAt(0))], i.name || "picture.png", { type: i.type });
async function editMessage(item) {
  const draft = draftOf(ui.id), d = item.data, id = ui.id, now = draft.edit && chat.items.get(draft.edit);
  if (now && now !== item && draft.text !== now.data.text && !(await confirmed("Edit this one instead?", "What you changed in the other message is lost.", "Edit this one")) || ui.id !== id) return;
  if (!draft.edit) draft.before = { text: draft.text, files: draft.files };
  Object.assign(draft, { edit: item.id, kept: [...(d.files || [])], files: (d.images || []).map(asFile) });
  setDraft(id, d.text);
  showAttached();
  ui.text.focus();
}
function endEdit(restore) {
  const draft = draftOf(ui.id);
  if (!draft.edit) return;
  draft.edit = null; draft.kept = [];
  if (restore) { draft.files = draft.before.files; setDraft(ui.id, draft.before.text); }
  showAttached();
  ui.text.focus();
}
function putBack(id, back) { // a message you took back, in the message box again
  const draft = draftOf(id);
  draft.files = [...(back.images || []).map(asFile), ...draft.files];
  setDraft(id, [back.text, draft.text].filter((t) => t?.trim()).join("\n\n"));
  if (ui.id === id) { showAttached(); ui.text.focus(); }
  if (back.files?.length) say("Attached files are still in the workspace: " + back.files.join(", "));
}
async function undoMessage(item) {
  const id = ui.id;
  if (!(await confirmed("Take this message back?", "The model forgets it and everything after it. The text comes back to the message box. What the model changed stays: files, memory and scheduled tasks." + (info()?.state !== "idle" ? " The model is stopped." : ""), "Take it back"))) return;
  putBack(id, await api("POST", "chats/" + id + "/rewind/" + item.id));
}

const rewriting = new Map(); // the waiting messages that you're changing, one in a chat -> {text: what you wrote so far, letGo: tells other windows that you're done}
const keepRewrite = (id, item, text) => tab.set("rewrite-" + id, JSON.stringify({ item: item.id, text, was: item.data.text }));
async function change(id, item, mine) { // begin to change one, or go on after a reload
  rewriting.set(item.id, mine);
  try { await api("POST", "chats/" + id + "/waiting/" + item.id, { held: true }); } catch (e) { rewriting.delete(item.id); throw e; }
  keepRewrite(id, item, mine.text ?? item.data.text);
  if (!mine.letGo) navigator.locks?.request("message-" + item.id, () => new Promise((done) => { mine.letGo = done; }));
  if (ui.id === id && chat.items.has(item.id)) draw(chat.items.get(item.id), true);
}
async function changeAgain(id) { // what you wrote in a waiting message survives a reload of this tab, and a restart of Qubane, which doesn't know of it any more
  const left = JSON.parse(tab.get("rewrite-" + id) || "null"), item = left && chat.items.get(left.item), mine = left && rewriting.get(left.item);
  if (!left || mine && (mine.done || item?.data.state === "waiting" && item.data.held)) return;
  try {
    if (item?.data.state !== "waiting") throw new Problem("The message you were changing isn't waiting any more.");
    await change(id, item, mine || { text: left.text });
  } catch (e) {
    rewriting.delete(left.item);
    mine?.letGo?.();
    tab.set("rewrite-" + id, "");
    if (left.text === left.was) return; // it was sent as it is
    putBack(id, { text: left.text });
    say(e.message + " What you wrote is in the message box.");
  }
}
function rewrite(item, d) {
  const id = ui.id, at = "chats/" + id + "/waiting/" + item.id, mine = rewriting.get(item.id);
  const text = el("textarea", { rows: "1", "aria-label": "Your message", value: mine.text ?? d.text });
  const fit = () => { text.style.height = "auto"; text.style.height = Math.min(320, text.scrollHeight + 2) + "px"; };
  const done = async (save) => { mine.done = true; try { await api("POST", at, save ? { held: false, text: text.value } : { held: false }); } catch (e) { mine.done = false; changeAgain(id); throw e; } rewriting.delete(item.id); tab.set("rewrite-" + id, ""); mine.letGo?.(); const now = chat.items.get(item.id); if (now?.data.state === "waiting") Object.assign(now.data, { held: false }, save && { text: text.value.trim() }); chat.nodes.get(item.id)?.querySelector(".rewrite")?.remove(); if (now) draw(now, true); ui.text?.focus(); };
  const save = attempt(() => done(true)), leave = attempt(() => done(false));
  text.addEventListener("input", () => { mine.text = text.value; keepRewrite(id, item, text.value); fit(); }); // it stays when you look at another chat meanwhile
  text.addEventListener("keydown", (e) => { if (e.isComposing) return; if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); save(); } else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); leave(); } });
  requestAnimationFrame(() => { fit(); text.focus(); text.setSelectionRange(text.value.length, text.value.length); });
  return el("div", { class: "rewrite" }, text, el("div", { class: "buttons" }, el("button", { class: "button small", type: "button", onclick: leave }, "Cancel"), el("button", { class: "button small main", type: "button", onclick: save }, "Save")));
}
function waits(item, d, busy) { // what you can do with a message that wasn't sent yet
  const id = ui.id, at = "chats/" + id + "/waiting/" + item.id;
  const edit = attempt(async () => {
    const other = ui.items.querySelector(".rewrite textarea");
    if (other) return other.focus(); // one at a time
    await change(id, item, {});
  });
  return el("div", { class: "turn-back stays" }, act("arrow-up", busy && !d.held ? "Stop this step and send now" : "Send now", attempt(() => (d.held ? api("POST", at, { held: false, text: d.text }) : api("POST", "chats/" + id + "/now")))),
    act("pencil", "Edit", edit), act("undo-2", "Take it back", attempt(async () => putBack(id, await api("DELETE", at)))), el("span", { class: "when" }, d.held ? "Not sent" : !busy ? "Not sent yet" : state.settings.messages === "turn" ? "Sent when the model is done" : "Sent after this step"));
}
function drawUser(item, d) {
  if (d.state === "waiting" && d.held && rewriting.has(item.id)) return [rewrite(item, d)];
  const waiting = d.state === "waiting", busy = info()?.state !== "idle", called = d.skill && d.text.match(/^\/\S+/)?.[0];
  if (d.task) return [fold(item, "tool_calls", el("span", { class: "line" }, icon("calendar-clock"), el("span", { class: "what" }, el("b", {}, "Scheduled"), d.task.name), el("span", { class: "how" }, [moment(item.created), d.task.late && "late, it was due " + moment(d.task.due)].filter(Boolean).join(", "))),
    [el("p", { class: "notice task" }, d.text), el("button", { class: "link more", type: "button", onclick: showTasks }, "Show scheduled tasks")])];
  const tools = !waiting && el("div", { class: "turn-back" }, stamp(item.created), ...(d.at && !info()?.parent ? [act("pencil", "Edit", () => editMessage(item)), act("undo-2", "Take it back", attempt(() => undoMessage(item)))] : []));
  return [el("div", { class: "bubble" }, d.images?.length ? el("div", { class: "thumbs" }, ...d.images.map((i) => picture("data:" + i.type + ";base64," + i.data, i.name || "Picture"))) : null, called ? [el("b", {}, called), d.text.slice(called.length)] : d.text),
    d.files?.length ? el("div", { class: "under" }, ...d.files.map((f) => el("span", {}, f.replace(/^.*\//, "") + " is in the workspace"))) : null, waiting ? waits(item, d, busy) : tools];
}

const seconds = (n) => { n = Math.max(1, Math.round(n)); const h = Math.floor(n / 3600), m = Math.floor(n % 3600 / 60); return h ? h + "h " + m + "m" : m ? m + "m " + n % 60 + "s" : n + "s"; };
// How long something has been going on. It counts by itself, without drawing anything else.
const counting = (from, before = "") => el("span", { class: "how counts", "data-from": from, "data-before": before }, before + passed(from));
const passed = (from) => { const n = Date.now() / 1000 - state.skew - from; return n < 1 ? "" : seconds(n); };
setInterval(() => { if (!document.hidden) for (const n of document.querySelectorAll(".counts")) { const t = passed(Number(n.dataset.from)); if (t) n.textContent = n.dataset.before + t; } }, 1000);
// When a message was written: the time, and for one of another day the date as well.
const stamp = (at) => { const d = new Date(at * 1000), today = d.toDateString() === new Date().toDateString(); return el("time", { class: "stamp", datetime: d.toISOString(), title: d.toLocaleString(undefined, { dateStyle: "full", timeStyle: "short" }) }, today ? d.toLocaleTimeString(undefined, { timeStyle: "short" }) : d.toLocaleString(undefined, { dateStyle: "short", timeStyle: "short" })); };
const cut = (d) => (d.state === "cut" ? el("div", { class: "under" }, "This was cut off by an error, so the model doesn't remember it.") : d.state === "stopped" ? el("div", { class: "under" }, "Stopped") : null);
const drawText = (item, d) => [markdown(d.text), cut(d), d.state !== "writing" && el("div", { class: "below" }, stamp(item.created), act("copy", "Copy", attempt(async (e) => {
  const button = e.currentTarget;
  await navigator.clipboard.writeText(item.data.text);
  button.replaceChildren(icon("check"));
  setTimeout(() => button.replaceChildren(icon("copy")), 1500);
})))];

function drawReasoning(item, d) {
  const effort = d.effort !== "none" && EFFORT[d.effort] && EFFORT[d.effort].toLowerCase() + " effort";
  const head = (d.state === "writing" ? "Thinking" : d.seconds ? "Thought for " + seconds(d.seconds) : "Thought") + (effort ? ", " + effort : "");
  return fold(item, "reasoning", el("span", { class: "line" }, icon("lightbulb"), el("span", { class: "what" }, head), d.state === "writing" && d.started && counting(d.started)), el("div", { class: "thought" }, markdown(d.text), cut(d)));
}

function long(item, text, node, most = 14) { // long output starts folded
  const count = text.split("\n").length;
  if (count <= most && text.length < 3000) return node;
  if (whole.has(item.id)) return [node, el("button", { class: "link more", type: "button", onclick: () => { whole.delete(item.id); draw(item, true); } }, "Show less")];
  return null;
}
function output(item, text, most) {
  if (!text) return null;
  const all = long(item, text, el("pre", { class: "output more", tabindex: "0" }, text), most);
  if (all) return all;
  const rows = text.split("\n"), running = item.data.state === "running";
  const part = (running ? rows.slice(-10) : rows.slice(0, 10)).join("\n").slice(running ? -2500 : 0, running ? undefined : 2500);
  return [el("pre", { class: "output more", tabindex: "0" }, part), el("button", { class: "link more", type: "button", onclick: () => { whole.add(item.id); draw(item, true); } }, "Show all " + rows.length.toLocaleString() + " lines")];
}

function diff(before, after) { // the lines that changed, by longest common subsequence
  const a = before.split("\n"), b = after.split("\n");
  if (a.length * b.length > 400000) return [...a.map((t) => ["removed", t]), ...b.map((t) => ["added", t])];
  const best = Array.from({ length: a.length + 1 }, () => new Uint16Array(b.length + 1));
  for (let i = a.length - 1; i >= 0; i--) for (let j = b.length - 1; j >= 0; j--) best[i][j] = a[i] === b[j] ? best[i + 1][j + 1] + 1 : Math.max(best[i + 1][j], best[i][j + 1]);
  const out = [];
  let i = 0, j = 0;
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && a[i] === b[j]) { out.push(["same", a[i]]); i++; j++; }
    else if (j >= b.length || (i < a.length && best[i + 1][j] >= best[i][j + 1])) out.push(["removed", a[i++]]);
    else out.push(["added", b[j++]]);
  }
  return out;
}

// A command for one line: how it begins. All of it is there when the step is opened.
function brief(command = "") {
  const all = command.trim(), line = all.split("\n")[0], text = line.length > 80 ? line.slice(0, 80).trimEnd() : line;
  return { text: text + (text === all ? "" : " …"), whole: text === all };
}
const IMAGES = { shell: "square-terminal", read: "file-text", write: "file", edit: "pencil", webfetch: "globe", websearch: "search", request_folder: "folder", ask_user: "message-square", background: "bot", install_packages: "package", show: "eye", browser: "globe", spawn_agent: "bot", finish: "circle-check", schedule: "calendar-clock", skill: "book-open", memory: "brain", mcp: "plug" };
const atWork = (d) => ["waiting", "starting", "working"].includes(d.agent);
function drawTool(item, d) {
  if (d.name === "request_folder" && d.state === "waiting") return drawRequest(item, d);
  if (d.name === "mcp" && d.state === "waiting") return permitCard(item, d);
  if (d.name === "ask_user" && d.input?.question) return drawQuestion(item, d);
  if (d.proposed) return proposal(item, d.proposed, output(item, d.proposed.text));
  const i = d.input || {};
  const name = (text, ...rest) => el("span", { class: "what" }, el("b", {}, text), ...rest);
  const done = (yes, no) => (["failed", "stopped"].includes(d.state) ? no : yes);
  let what = name(d.label), more = null, file = null;
  if (d.name === "shell") { const { text, whole } = brief(i.command); what = i.about ? el("span", { class: "what brief" }, el("b", {}, i.about)) : el("span", { class: "what brief" }, el("b", {}, d.job_state === "running" ? "Runs" : "Ran"), el("code", {}, text)); more = [(i.about || !whole) && i.command && el("pre", { class: "output command more", tabindex: "0" }, i.command), output(item, d.output)]; }
  else if (d.name === "read") { what = name(done("Read", "Tried to read"), el("code", {}, i.path || ""), d.lines ? " " + d.lines + (d.lines === 1 ? " line" : " lines") : ""); more = d.image && el("div", { class: "more" }, picture(d.image, i.path || "Picture")); }
  else if (d.name === "write") { what = name(done("Wrote", "Tried to write"), el("code", {}, i.path || "")); more = output(item, i.content, 8); }
  else if (d.name === "edit") {
    what = name(done("Changed", "Tried to change"), el("code", {}, i.path || ""), d.line ? " line " + d.line : "");
    if (i.old !== undefined && i.new !== undefined) {
      const rows = diff(i.old, i.new), text = rows.map((r) => r[1]).join("\n");
      const node = (part) => el("pre", { class: "output more", tabindex: "0" }, ...part.map(([k, t]) => el("span", { class: k }, (k === "added" ? "+ " : k === "removed" ? "- " : "  ") + t)));
      more = long(item, text, node(rows), 24) || [node(rows.slice(0, 20)), el("button", { class: "link more", type: "button", onclick: () => { whole.add(item.id); draw(item, true); } }, "Show all " + rows.length + " lines")];
    }
  } else if (d.name === "webfetch") { what = name(done("Fetched", "Tried to fetch"), link(d.url || i.url || "", d.title || i.url || "")); more = i.question && [el("p", { class: "notice task" }, i.question), d.answer && el("div", { class: "more" }, markdown(d.answer), el("p", { class: "notice" }, "Answered by " + d.answered))]; }
  else if (d.name === "websearch") { what = name(done("Searched", "Tried to search"), i.query || ""); more = d.links?.length ? el("ul", { class: "found" }, ...d.links.map((l) => el("li", {}, link(l.url, l.title || l.url)))) : null; }
  else if (d.name === "show") {
    what = name(done("Shown", "Tried to show"), d.port ? el("button", { class: "link", type: "button", onclick: attempt(() => openApp(d.port, i.title)) }, (i.title || "The app") + " on port " + d.port) : d.path ? el("button", { class: "link", type: "button", onclick: attempt(() => openFile(d.path, i.title)) }, i.title || d.path) : el("code", {}, i.path || "port " + i.port));
  }
  else if (d.name === "browser") {
    const about = { open: ["Opened", i.url], look: ["Looked at", d.title || "the page"], click: ["Clicked", d.title && "on " + d.title], type: ["Typed", i.text], press: ["Pressed", i.key], select: ["Chose", i.text], scroll: ["Scrolled", i.direction || ""], screenshot: ["Took a picture of", d.title || "the page"],
      hover: ["Pointed at something"], back: ["Went back"], forward: ["Went forward"], reload: ["Loaded the page again"], wait: ["Waited", i.text ? "for " + i.text : ""], script: ["Ran in the page", i.text], console: ["Read the page's messages"], dialog: ["Answered the page", i.text], upload: ["Uploaded", i.path], resize: ["Changed the size", i.width ? i.width + " x " + i.height : ""],
      tabs: ["Listed the tabs"], switch: ["Went to tab", String(i.tab ?? "")], close: ["Closed a tab"] }[i.action] || ["Browser"];
    what = name(d.held ? "Waited for you to give the browser back" : about[0], !d.held && about[1] ? (["script", "press"].includes(i.action) ? el("code", {}, about[1]) : about[1]) : "");
    if (d.state === "running") file = el("button", { class: "link", type: "button", onclick: attempt((e) => { e.preventDefault(); e.stopPropagation(); return openBrowser(); }) }, info()?.browser?.blocked ? "Waits for you" : "Watch");
    more = d.image ? el("div", { class: "more" }, picture(d.image, d.title || "The page")) : i.action === "script" && i.text?.length > 60 ? el("pre", { class: "output more", tabindex: "0" }, i.text) : null;
  }
  else if (d.name === "finish") what = name(done(d.reason ? "Finished" : "Checked whether anything is left", "Tried to finish"));
  else if (d.name === "schedule") {
    what = i.action === "list" ? name("Looked at its scheduled tasks") : name({ create: done("Scheduled", "Tried to schedule"), change: done("Rescheduled", "Tried to change a task"), delete: done("Deleted the task", "Tried to delete a task") }[i.action] || "Scheduled tasks", d.planned || i.name || "");
    more = i.action !== "list" && d.state === "done" && [i.prompt && el("p", { class: "notice task" }, i.prompt), el("button", { class: "link more", type: "button", onclick: showTasks }, "Show scheduled tasks")];
  } else if (d.name === "skill") what = name(i.action === "propose" ? "Tried to propose a skill" : done("Used the skill", "Tried to use a skill"), i.name || i.folder || "");
  else if (d.name === "mcp") {
    what = i.action === "look" ? name(done("Looked at", "Tried to look at"), i.tool ? el("code", {}, i.tool) : "the tools", " of ", d.server || i.server || "") : d.answer === "declined" ? name("You didn't allow", el("code", {}, i.tool || ""), " in ", d.server || i.server || "") : name(done("Used", "Tried to use"), el("code", {}, i.tool || ""), " in ", d.server || i.server || "");
    const given = Object.keys(i.arguments || {}).length ? JSON.stringify(i.arguments, null, 1) : "";
    more = given || d.output || d.image ? el("div", { class: "more" }, given && el("pre", { class: "output", tabindex: "0" }, given), d.output && output(item, d.output), d.image && [d.image, ...(d.pictures || [])].map((p) => picture(p, "From " + d.server))) : null;
  }
  else if (d.name === "memory") {
    what = name(done(i.old && !i.new ? "Forgot something in" : "Remembered in", "Tried to change"), d.bucket || i.bucket || "");
    if (i.new !== undefined) more = el("pre", { class: "output more", tabindex: "0" }, ...(i.old ? diff(i.old, i.new) : i.new.split("\n").map((t) => ["added", t])).filter(([k, t]) => t || k === "same").map(([k, t]) => el("span", { class: k }, (k === "added" ? "+ " : k === "removed" ? "- " : "  ") + t)));
  }
  else if (d.name === "install_packages") what = name(done("Installed", "Tried to install"), (i.packages || []).join(", "));
  else if (d.name === "request_folder") what = name(d.answer === "approved" ? "You shared" : d.answer === "declined" ? "You didn't share" : "Asked for", d.real || i.path ? el("code", {}, d.real || i.path) : "a folder", d.answer === "approved" ? { read: " read-only", review: " with review", write: " with direct write" }[d.level] : "");
  else if (d.name === "spawn_agent") {
    what = name("Subagent", i.title || "");
    more = [d.child && el("p", { class: "links" }, el("button", { class: "link", type: "button", onclick: () => openChat(d.child) }, atWork(d) ? "Watch it work" : "See what it did"), atWork(d) && el("button", { class: "link", type: "button", onclick: attempt(() => api("POST", "chats/" + d.child + "/halt")) }, "Stop it")), d.model && el("p", { class: "notice" }, "The model chose " + (state.models.find((m) => m.id === d.model)?.name || d.model) + "."), d.trouble && el("p", { class: "problem" }, d.trouble), i.task && el("p", { class: "notice task" }, i.task), d.result && el("div", { class: "more" }, markdown(d.result))];
  }
  else if (d.name === "background") {
    const of = i.id && [...chat.items.values()].find((x) => (x.data.child || x.data.job) === i.id)?.data.input, called = of?.title || of?.about || (of?.command ? el("code", {}, brief(of.command).text) : i.id || "whatever ends next");
    what = i.action === "list" ? name("Looked at its background work") : name({ output: done("Looked at", "Tried to look at"), message: done("Told", "Tried to tell"), stop: done("Stopped", "Tried to stop"), wait: d.state === "running" ? "Waits for" : "Waited for" }[i.action] || "Background work", called);
    more = i.text && el("p", { class: "notice task" }, i.text);
  }
  if (["write", "edit"].includes(d.name) && d.state === "done" && kindOf(i.path || "")) file = el("button", { class: "link", type: "button", onclick: attempt((e) => { e.stopPropagation(); return openFile(i.path); }) }, "Open");
  const time = (n) => (n >= 1 ? (d.name === "shell" ? "for " : "took ") + seconds(n) : ""), ended = (word, n) => word + (n >= 1 ? " after " + seconds(n) : "");
  const how = d.job_state ? { running: "", done: time(d.took), stopped: ended("stopped", d.took), failed: ended("failed", d.took) }[d.job_state] : ["request_folder", "ask_user"].includes(d.name) && d.state === "done" ? "" : d.agent && d.state === "done" ? { waiting: "waits for its turn", stopped: ended("stopped", d.took), failed: ended("failed", d.took) }[d.agent] ?? (atWork(d) ? "" : time(d.took))
    : { writing: "writing", running: "", done: time(d.seconds), stopped: ended("stopped", d.seconds), failed: ended("failed", d.seconds) }[d.state] ?? "";
  const since = d.job_state === "running" ? d.began : d.state === "running" ? d.started : ["starting", "working"].includes(d.agent) ? d.began : null;
  const exit = d.state === "done" && !d.timed_out && d.exit_code > 0 && d.job_state !== "stopped";
  const result = exit ? "exit code " + d.exit_code + ((d.took ?? d.seconds) >= 1 ? " after " + seconds(d.took ?? d.seconds) : "") : d.timed_out ? "stopped after " + seconds(d.seconds) : how, short = d.out_of_memory;
  const line = [icon(IMAGES[d.name] || "settings"), what, file, since && counting(since), result && el("span", { class: "how" + (exit || d.state === "failed" || d.agent === "failed" || d.timed_out ? " failed" : "") }, result), short && el("span", { class: "how failed" }, "ran out of memory")];
  const inside = [d.state === "failed" && d.text ? el("p", { class: "problem" }, d.text) : null, short ? el("p", { class: "problem" }, short.replace("The user", "You")) : null, typeof d.said === "string" && d.said ? el("p", { class: "notice" }, "You said: " + d.said) : null, ...[more].flat(3)].filter(Boolean);
  if (d.name === "shell" && inside.length && !d.output && d.state !== "writing") inside.push(el("p", { class: "notice" }, d.state === "running" || d.job_state === "running" ? "No output yet." : "No output."));
  return inside.length ? fold(item, "tool_calls", el("span", { class: "line" }, ...line), inside) : el("div", { class: "line" }, ...line);
}

function levels(name, level) {
  return el("fieldset", { class: "choices" },
    ...[["read", "Read-only", "The model can look, but not change anything."], ["review", "Review changes", "The model works on a layer of its own. You decide which changes reach the real folder."], ["write", "Direct write", "Changes happen in the real folder at once, with no undo."]].map(([v, title, text]) =>
      el("label", {}, el("input", { type: "radio", name, value: v, checked: v === level }), el("span", {}, el("strong", {}, title), " ", el("span", { class: "hint" }, text)))));
}

const answers = new Map(); // what you typed for a question so far: it stays when you look at another chat meanwhile
function drawQuestion(item, d) {
  const { question, choices = [] } = d.input;
  if (d.state !== "waiting") return el("div", { class: "asked" }, markdown(question), d.state === "failed" ? el("p", { class: "problem" }, d.text || "It couldn't be asked.") : d.answer && d.answer !== "none" ? el("p", {}, el("span", { class: "notice" }, "You answered "), el("b", {}, d.answer)) : null);
  const own = el("input", { type: "text", placeholder: "Something else", "aria-label": "Something else", autocomplete: "off", value: answers.get(item.id) || "", oninput: () => { answers.set(item.id, own.value); go.hidden = !own.value.trim(); } });
  const reply = (body) => attempt(async () => { const all = box.querySelectorAll("button, input"); for (const b of all) b.disabled = true; try { await api("POST", "chats/" + ui.id + "/answer/" + item.id, body); answers.delete(item.id); ui.text?.focus(); } catch (x) { for (const b of all) b.disabled = false; throw x; } })();
  const go = act("arrow-up", "Answer", () => reply({ text: own.value }));
  go.hidden = !own.value.trim();
  own.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.isComposing && own.value.trim()) { e.preventDefault(); reply({ text: own.value }); } });
  const letter = (n) => el("span", { class: "letter", "aria-hidden": "true" }, "ABCDE"[n]);
  const box = el("div", { class: "ask question" }, markdown(question), el("div", { class: "answers" },
    ...choices.map((c, n) => el("button", { type: "button", onclick: () => reply({ choice: n }) }, letter(n), el("span", {}, el("span", {}, c.label), c.description && el("span", { class: "hint" }, c.description)))),
    el("label", {}, letter(choices.length), own, go)));
  return box;
}
function drawRequest(item, d) {
  const path = el("input", { class: "field", value: d.real, spellcheck: "false", "aria-label": "Folder", readonly: d.raise && "" });
  if (d.pick !== undefined) return drawPick(item, d);
  const note = el("input", { class: "field", placeholder: "Add a note for the model (optional)", "aria-label": "Note for the model" });
  const choice = levels("level-" + item.id, d.raise || d.access === "write" ? "review" : "read");
  const careful = el("div", {});
  const warn = (texts) => careful.replaceChildren(...texts.map((t) => el("p", { class: "careful" }, t)));
  const picked = () => choice.querySelector("input:checked").value;
  const look = async () => { try { const r = await api("POST", "chats/" + ui.id + "/look", { path: path.value, level: picked() }); warn([r.reason, ...r.warnings].filter(Boolean)); } catch (e) { warn([e.message]); } };
  choice.addEventListener("change", look);
  path.addEventListener("change", look);
  warn(d.warnings || []);
  look();
  const reply = (approve) => attempt(async () => {
    const body = { approve, path: path.value, level: picked(), message: note.value };
    try { await api("POST", "chats/" + ui.id + "/answer/" + item.id, body); } catch (e) {
      if (!e.confirm || !(await confirmed("Share this folder?", e.message, "Share it anyway"))) throw e;
      await api("POST", "chats/" + ui.id + "/answer/" + item.id, { ...body, path: e.path || body.path, seen: e.path, confirmed: true });
    }
  });
  return el("div", { class: "ask" }, el("h3", {}, (d.raise ? "The model wants to change files in a folder" : d.access === "write" ? "The model wants to read and change a folder" : "The model wants to read a folder")),
    el("p", { class: "reason" }, "“" + d.reason + "”"), d.raise ? path : el("div", { class: "with-button" }, path, el("button", { class: "button", type: "button", onclick: () => shareDialog({ pick: (p) => { path.value = p; look(); } }) }, "Browse")), choice, careful, note,
    el("div", { class: "buttons" }, el("button", { class: "button main", type: "button", onclick: reply(true) }, d.raise ? "Allow" : "Share folder"), el("button", { class: "button", type: "button", onclick: reply(false) }, "Don't share")));
}

function drawPick(item, d) { // The model doesn't know where it is, so you choose the folder
  const list = el("div", { class: "picks" }), level = levelSelect(d.access === "write" ? "review" : "read"), about = el("span", { class: "hint" }), careful = el("div", {}), go = el("button", { class: "button main", type: "button", disabled: true }, "Share folder");
  let picked = "", found = null, recent = [], byHand = false;
  const look = async () => {
    about.textContent = ABOUT[level.value];
    const p = picked, r = p && await api("POST", "chats/" + ui.id + "/look", { path: p, level: level.value }).catch((e) => ({ reason: e.message, warnings: [] }));
    if (p === picked) careful.replaceChildren(...(r ? [r.reason, ...r.warnings].filter(Boolean) : []).map((t) => el("p", { class: "careful" }, t)));
  };
  const take = (p, access) => {
    picked = p;
    if (!byHand && d.access !== "write") level.value = access === "review" ? "review" : "read"; // never more than you gave it before
    go.disabled = false; go.textContent = "Share " + nameOf(p);
    draw(); look();
  };
  const draw = () => list.replaceChildren(...[found, ...recent].filter(Boolean).map((r) => recentRow(r, { "aria-pressed": String(r.path === picked), onclick: () => take(r.path, r.level) }, r.path === picked && icon("check"))),
    el("button", { type: "button", class: "file-row", onclick: () => shareDialog({ pick: (p) => { found = recent.some((r) => r.path === p) ? null : { name: nameOf(p), path: p }; take(p); } }) }, icon("folder-open"), el("span", {}, "Browse…")));
  level.addEventListener("change", () => { byHand = true; look(); });
  const reply = (approve) => attempt(async () => {
    if (approve && !(await sure(picked, level.value))) return;
    const body = { approve, path: picked, level: level.value };
    try { await api("POST", "chats/" + ui.id + "/answer/" + item.id, body); } catch (e) {
      if (!e.confirm || !(await confirmed("Share this folder?", e.message, "Share it anyway"))) throw e;
      await api("POST", "chats/" + ui.id + "/answer/" + item.id, { ...body, path: e.path || body.path, seen: e.path, confirmed: true });
    }
  });
  go.addEventListener("click", reply(true));
  draw(); look();
  api("GET", "folders").then((r) => { recent = r.recent.filter((x) => !x.gone).slice(0, 3); draw(); }).catch(() => {});
  return el("div", { class: "ask" }, el("h3", {}, d.pick || "Which folder does the model need?"), el("p", { class: "reason" }, "“" + d.reason + "”"), list, el("div", { class: "access" }, level, about), careful,
    el("div", { class: "buttons" }, go, el("button", { class: "button", type: "button", onclick: reply(false) }, "Don't share")));
}

const drawError = (item, d) => el("div", {}, el("p", {}, d.text), d.retry && info()?.state === "idle" ? el("button", { class: "button", type: "button", onclick: attempt(() => api("POST", "chats/" + ui.id + "/retry")) }, "Try again") : null);
const drawNotice = (item, d) => {
  const message = d.edit && info()?.state === "idle" && chat.items.get(d.edit);
  return el("div", { class: "notice" }, el("p", {}, d.text), message ? el("button", { class: "button small", type: "button", onclick: () => editMessage(message) }, "Edit message") : null);
};
const drawSummary = (item, d) => el("details", {}, el("summary", { class: "notice" }, d.state === "writing" ? "Summarizing the chat" : d.state === "done" ? "The model now works from a summary of everything above. Read it" : "Summarizing didn't work, so nothing changed"), markdown(d.text));

document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || e.defaultPrevented || menuOpen() || document.querySelector("dialog")) return;
  if ($("chats").classList.contains("shown")) hideRail();
  else if (innerWidth <= 980 && filesOpen()) toggleFiles(false);
  else if (innerWidth <= 1080) leavePanel();
});
// A file dropped beside the message box would replace the page.
const intoText = (e) => !e.dataTransfer?.types.includes("Files") && e.target.closest?.("[contenteditable=true], textarea, input"); // moving text within a document
addEventListener("dragover", (e) => { if (!intoText(e)) e.preventDefault(); });
addEventListener("drop", (e) => { if (e.defaultPrevented || intoText(e)) return; e.preventDefault(); if (ui.composer?.isConnected && e.dataTransfer?.files.length) attach([...e.dataTransfer.files]); });
$("main").addEventListener("pointerdown", (e) => { if (e.target.closest(".rail-open")) return; hideRail(); if (innerWidth <= 980 && filesOpen() && !e.target.closest(".top")) toggleFiles(false); });

listen();
