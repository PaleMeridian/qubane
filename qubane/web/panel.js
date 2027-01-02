// The panel next to the chat: changes to review, files the model shows, apps, and the browser.
import { el } from "/md.js";
import { act, app } from "/ui.js";
import { icon } from "/icons.js";

const box = document.getElementById("view");
const strip = el("div", { class: "strip", role: "tablist", "aria-label": "Open in the panel" }), panes = el("div", { class: "panes" }), wide = el("span", {});
const tabs = new Map(); // key -> {key, title, tab, pane, onclose}, in the order they stand
let front = null, width = 0;
export { app };

const widen = () => wide.replaceChildren(act(box.classList.contains("wide") ? "minimize-2" : "maximize-2", box.classList.contains("wide") ? "Narrower" : "Wider", () => { box.classList.toggle("wide"); widen(); }, { class: "wider" }));
box.append(el("div", { class: "grip", onpointerdown: drag }), el("div", { class: "strip-row" }, strip, wide, act("x", "Close the panel", () => leavePanel())), panes);
widen();

export const showing = () => (box.hidden ? "" : front?.key || "");
export const panelOpen = (key) => (key ? tabs.has(key) : !box.hidden && tabs.size > 0);
export function hidePanel(hide = true) { // the tabs stay
  if (!tabs.size || box.hidden === hide) return;
  box.hidden = hide;
  if (!hide) app.makeRoom?.(true);
}

// One tab, or all of them.
export function closePanel(key, byHand) {
  const gone = key ? [tabs.get(key)].filter(Boolean) : [...tabs.values()], order = [...tabs.keys()];
  if (!gone.length) return;
  for (const t of gone) {
    tabs.delete(t.key);
    t.tab.remove();
    empty(t, byHand);
  }
  if (gone.includes(front)) {
    const at = order.indexOf(front.key);
    front = null;
    const next = [...order.slice(at + 1), ...order.slice(0, at).reverse()].find((k) => tabs.has(k));
    if (next) bring(next);
  }
  if (tabs.size) return;
  box.hidden = true;
  box.classList.remove("wide");
  widen();
  app.makeRoom?.(false);
}
export async function leavePanel(key) { // you close it yourself: a document that can't be saved asks first, and may stay
  for (const t of key ? [tabs.get(key)] : [...tabs.values()]) if (t?.hold && !(await t.hold())) return;
  closePanel(key, true);
}
export const closeApps = () => { for (const [k, t] of [...tabs]) if (k.startsWith("app-") || t.pane.querySelector(".page iframe")) closePanel(k); }; // apps and HTML pages
function empty(t, byHand) { // a document that is still being saved stays a moment longer, out of sight
  const old = t.pane, busy = t.onclose?.(byHand);
  t.onclose = null;
  if (busy instanceof Promise) { old.classList.remove("front"); old.classList.add("leaving"); busy.finally(() => old.remove()); } else old.remove();
}

export function bring(key) {
  const t = tabs.get(key);
  if (!t) return;
  if (front !== t) {
    const had = front?.tab.contains(document.activeElement);
    for (const o of tabs.values()) { o.pane.classList.toggle("front", o === t); o.pane.inert = o !== t; o.tab.classList.toggle("on", o === t); const b = o.tab.firstChild; b.setAttribute("aria-selected", o === t); b.tabIndex = o === t ? 0 : -1; }
    front = t;
    if (had) t.tab.firstChild.focus();
  }
  t.tab.classList.remove("fresh");
  if (box.hidden) { box.hidden = false; app.makeRoom?.(true); }
  t.tab.scrollIntoView({ block: "nearest", inline: "nearest" });
}
strip.addEventListener("keydown", (e) => {
  const list = [...tabs.keys()], step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
  if (step && front) { e.preventDefault(); bring(list[(list.indexOf(front.key) + step + list.length) % list.length]); front.tab.firstChild.focus(); }
  else if (e.key === "Delete" && front) { e.preventDefault(); leavePanel(front.key).then(() => front?.tab.firstChild.focus()); }
});
strip.addEventListener("wheel", (e) => { if (!e.deltaX && strip.scrollWidth > strip.clientWidth) { e.preventDefault(); strip.scrollLeft += e.deltaY; } }, { passive: false });

// A new tab, or new content for one that is there. fill: only when it's still there, and wherever it stands.
// behind: don't put it in front of what you're busy with. hold: asked before you close it. It stays when that gives false.
export function openPanel({ key, title, name, image = "file", sub, actions = [], body, onclose, hold, plain, fill, behind }) {
  let t = tabs.get(key);
  if (!t && fill) return onclose?.();
  const isNew = !t;
  if (!t) {
    t = { key };
    t.tab = el("div", { class: "tab", role: "presentation", onauxclick: (e) => { if (e.button === 1) { e.preventDefault(); leavePanel(key); } }, onmousedown: (e) => { if (e.button === 1) e.preventDefault(); } });
    tabs.set(key, t);
    strip.append(t.tab);
  } else empty(t);
  const label = name || title;
  if (t.label !== label || t.image !== image) {
    const had = t.tab.contains(document.activeElement);
    t.tab.replaceChildren(el("button", { class: "name", type: "button", role: "tab", title: sub ? title + "\n" + sub : title, "aria-selected": front === t, tabindex: front === t ? "0" : "-1", onclick: () => bring(key) }, icon(image), el("span", {}, label)), el("button", { class: "close", type: "button", tabindex: "-1", "aria-label": "Close " + label, onclick: () => leavePanel(key) }, icon("x")));
    if (had) t.tab.firstChild.focus();
  }
  Object.assign(t, { label, image, onclose, hold });
  t.pane = el("div", { class: "pane" + (front === t ? " front" : ""), role: "tabpanel", "aria-label": title, inert: front !== t }, (sub || actions.length > 0) && el("header", {}, el("div", { class: "hint", title: sub }, sub), ...actions), el("div", { class: "body" + (plain ? " plain" : "") }, body));
  panes.append(t.pane);
  if (!front || !fill && !behind) return bring(key);
  if (isNew) t.tab.classList.add("fresh");
  if (box.hidden && behind) { box.hidden = false; app.makeRoom?.(true); }
}

function drag(e) {
  e.preventDefault();
  const from = e.clientX, start = box.offsetWidth;
  box.classList.add("dragging"); // or a frame inside would swallow the mouse
  const move = (m) => { width = Math.min(innerWidth - 420, Math.max(320, start + from - m.clientX)); box.style.width = width + "px"; };
  const stop = () => { removeEventListener("pointermove", move); removeEventListener("pointerup", stop); box.classList.remove("dragging"); };
  addEventListener("pointermove", move);
  addEventListener("pointerup", stop);
}

// ---------------------------------------------------------------- review changes

const WHAT = { new: "new", changed: "changed", deleted: "deleted", renamed: "renamed", link: "link", "new folder": "new folder" };
const PICTURES = { png: "png", jpg: "jpeg", jpeg: "jpeg", gif: "gif", webp: "webp", bmp: "bmp", avif: "avif", ico: "x-icon" };
const left_out = new Map(); // what you unticked stays unticked when the list is read again: the tab's key -> "what path"
const mark = (c) => c.what + " " + c.path;

export function diffLines(text) {
  return el("pre", { class: "output more", tabindex: "0" }, ...text.replace(/\n$/, "").split("\n").map((line) =>
    el("span", { class: line[0] === "+" ? "added" : line[0] === "-" ? "removed" : line[0] === "@" ? "place" : "same" }, line || " ")));
}

export async function review(folder) {
  const cid = app.chat.id, key = "review-" + folder.name, at = "chats/" + cid + "/folders/" + folder.name + "/review";
  const pictures = [], onclose = () => { for (const p of pictures.splice(0)) URL.revokeObjectURL(p); };
  openPanel({ key, title: "Changes to review", name: folder.name, image: "git-compare", sub: folder.path, body: el("p", { class: "hint" }, "Looking...") });
  const r = await app.api("POST", at);
  if (!panelOpen(key) || app.chat.id !== cid) return;
  const out = left_out.get(cid + key) || new Set(), changes = r.changes.filter((c) => c.part === undefined).sort((a, b) => (a.path < b.path ? -1 : 1));
  left_out.set(cid + key, out);
  const picked = new Set(changes.filter((c) => !c.problem && !c.conflict && !c.history && !out.has(mark(c))).map((c) => c.id));
  const choose = (c, on) => { if (on) { picked.add(c.id); out.delete(mark(c)); } else { picked.delete(c.id); out.add(mark(c)); } };
  const apply = el("button", { class: "button main", type: "button" }), undo = el("button", { class: "button", type: "button" });
  const all = el("input", { type: "checkbox", "aria-label": "All" });
  const boxes = new Map(), can = () => [...picked].filter((n) => !r.changes[n].problem); // the others can only be discarded
  const show = () => {
    const fit = can().length;
    apply.textContent = "Apply " + fit; undo.textContent = "Discard " + picked.size;
    apply.disabled = !fit; undo.disabled = !picked.size;
    all.checked = picked.size > 0 && picked.size === boxes.size; all.indeterminate = picked.size > 0 && picked.size < boxes.size;
    for (const [n, b] of boxes) b.checked = picked.has(n);
  };
  const finish = (really) => app.attempt(async () => {
    const ids = really ? can() : [...picked], count = ids.length;
    if (!really && !(await app.confirmed("Discard " + count + " of the model's changes?", "The model's version of them is lost. Your folder isn't touched.", "Discard them", { danger: true }))) return;
    const { results } = await app.api("POST", at + "/" + r.token, { ids, apply: really });
    const wrong = Object.entries(results).filter(([, text]) => text);
    await review(folder);
    if (wrong.length) app.say((count > wrong.length ? (really ? "Applied " : "Discarded ") + (count - wrong.length) + ", but not " : "Not " + (really ? "applied: " : "discarded: ")) + wrong.map(([n, text]) => r.changes[n].path + ": " + text).join("\n"));
    else app.say((really ? "Applied " : "Discarded ") + count + (count === 1 ? " change." : " changes."));
  });
  apply.addEventListener("click", finish(true));
  undo.addEventListener("click", finish(false));
  all.addEventListener("change", () => { for (const n of boxes.keys()) choose(r.changes[n], all.checked); show(); });
  const sides = async (d, c) => { // a picture, before and after
    const one = async (which) => {
      const src = URL.createObjectURL(new Blob([await app.raw(at + "/" + r.token + "/" + c.id + "/" + which)], { type: "image/" + PICTURES[d.name.split(".").pop().toLowerCase()] }));
      pictures.push(src);
      const size = el("figcaption", {}, d.pictures.length > 1 ? (which === "old" ? "Yours" : "The model's") : c.what === "changed" ? "The model's" : ""), shown = app.picture(src, (which === "old" ? "Before: " : "After: ") + d.name), img = shown.querySelector("img");
      img.addEventListener("load", () => { size.append((size.textContent ? ", " : "") + img.naturalWidth + " × " + img.naturalHeight); });
      img.addEventListener("error", () => shown.replaceWith(el("p", { class: "hint" }, "This picture can't be shown.")));
      return el("figure", {}, shown, size);
    };
    return [el("div", { class: "sides" }, ...await Promise.all(d.pictures.map(one))), d.note && el("p", { class: "hint" }, d.note), c.no_diff && el("p", { class: "hint" }, c.no_diff)].filter(Boolean);
  };
  const row = (c) => {
    const tick = el("input", { type: "checkbox", "aria-label": c.shown || c.path, onchange: (e) => { choose(c, e.target.checked); show(); } });
    boxes.set(c.id, tick);
    const inside = el("div", { class: "change-body" });
    const details = el("details", { ontoggle: async (e) => {
      if (!e.target.open || inside.firstChild) return;
      inside.append(el("p", { class: "hint" }, "Looking..."));
      try {
        const d = await app.api("GET", at + "/" + r.token + "/" + c.id);
        if (d.pictures) return inside.replaceChildren(...await sides(d, c));
        inside.replaceChildren(d.diff ? diffLines(d.diff) : el("p", { class: "hint" }, d.note), ...(d.cut ? [el("p", { class: "hint" }, "Only the first part is shown.")] : []));
      } catch (x) { inside.replaceChildren(el("p", { class: "problem" }, x.message)); }
    } }, el("summary", {}, el("span", { class: "path" }, c.from && [(c.shown_from || c.from) + (c.folder ? "/" : ""), el("span", { class: "to" }, " → ")], (c.shown || c.path) + (c.folder || c.what === "new folder" ? "/" : "")), el("span", { class: "kind " + c.what.replace(" ", "-") }, WHAT[c.what] + (c.folder ? ", " + c.files + (c.files === 1 ? " file" : " files") : "") + (c.runs ? ", becomes a program that can be run" : ""))), inside);
    return el("li", { class: "change" }, tick, el("div", {}, details,
      c.moved > 0 && el("p", { class: "careful" }, (c.moved === 1 ? "1 file from it is" : c.moved + " files from it are") + " in another place in this list. Apply both, or neither."),
      c.history && el("p", { class: "careful" }, "It has a git history in it (.git). Applying deletes that as well, and the model's own copy of the history isn't written to your folder."),
      c.conflict && el("p", { class: "careful" }, !c.now ? "You deleted this after the model changed it. Applying brings it back." : c.what === "new" ? "You made a file with this name too. Applying replaces yours." : c.what === "deleted" ? "You changed this after the model deleted it. Applying deletes your changes too." : "You changed this too, after the model first did. Applying replaces your version."),
      c.problem && el("p", { class: "problem" }, c.problem)));
  };
  const rows = changes.map(row);
  openPanel({ key, title: "Changes to review", name: folder.name, image: "git-compare", fill: true, onclose, sub: folder.path, actions: [el("button", { class: "bare", type: "button", onclick: app.attempt(() => review(folder)) }, "Refresh")],
    body: changes.length ? el("div", {},
      el("p", { class: "hint" }, "This is how things were when you opened it. Only what you apply is written to your folder."),
      r.cut && el("p", { class: "careful" }, "There are too many changes to show them all. Apply these first."),
      el("div", { class: "change-bar" }, el("label", {}, all, " All"), el("span", { class: "space" }), undo, apply),
      el("ul", { class: "changes" }, ...rows), r.git ? el("p", { class: "hint" }, r.git + " changed files inside .git stay with the model.") : null)
      : el("p", { class: "hint" }, "Nothing is waiting for your review" + (r.git ? ". " + r.git + " files inside .git were changed, and stay with the model." : ".")) });
  show();
  if (changes.length <= 4) for (const d of tabs.get(key).pane.querySelectorAll(".change details")) d.open = true;
}
