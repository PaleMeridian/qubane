// Choosing a folder to share: one you shared before, one you look for, or a path you type. Only you see these folders.
import { el } from "/md.js";
import { icon } from "/icons.js";
import { named } from "/links.js";
import { act, app, attempt, confirmed, dialog } from "/ui.js";

export const LEVEL = { read: "Read-only", review: "Review changes", write: "Direct write" };
export const ABOUT = { read: "Claude can read what's in this folder, and nothing beside it.", review: "Claude works on a layer of its own. You decide which changes reach the real folder.", write: "Changes happen in the real folder at once. There is no undo." };
const KINDS = { folder: "folder", drive: "archive", linux: "square-terminal", recent: "calendar-clock" };

export const nameOf = (path) => path.split(/[\\/]/).filter(Boolean).pop() || path;
const above = (path) => (/^[A-Za-z]:\\[^\\]*$/.test(path) ? path.slice(0, 3) : path.replace(/[\\/][^\\/]*$/, "") || "/");
export const recentRow = (r, more, right) => el("button", { type: "button", class: "file-row", title: r.path, disabled: r.gone, ...more }, icon("folder"), el("span", {}, el("span", {}, r.name), el("small", {}, r.gone ? "Not found any more" : above(r.path))), right);

export async function sure(path, level) { // direct write has no undo, so its risks come first
  if (level !== "write") return true;
  const { warnings } = await app.api("POST", "chats/" + app.chat.id + "/look", { path, level });
  return !warnings.length || confirmed(named("Let Claude change this folder?"), warnings.join(" "), "Allow direct write");
}

export function levelSelect(level) {
  return el("select", { class: "field", name: "level", "aria-label": "Access for this chat" }, ...Object.entries(LEVEL).map(([v, t]) => el("option", { value: v, selected: v === level }, t)));
}

// pick(path, level): instead of sharing it at once, such as for a question Claude asked. from: where to begin.
export function shareDialog({ pick, level: first = "read" } = {}) {
  const id = app.chat.id, path = el("input", { class: "field", name: "path", placeholder: "Choose a folder, or type its path", spellcheck: "false", autocomplete: "off", "aria-label": "Folder path" });
  const level = levelSelect(first), note = el("p", { class: "hint" }), careful = el("div", { role: "status" });
  const side = el("div", { class: "places" }), list = el("div", { class: "browse" });
  let turn = 0, view = 0, chosen = false, recent = [];
  const look = async () => {
    const mine = ++turn;
    note.textContent = named(ABOUT[level.value]);
    note.classList.toggle("careful", level.value === "write");
    if (!path.value.trim()) return careful.replaceChildren();
    let texts;
    try { const r = await app.api("POST", "chats/" + id + "/look", { path: path.value, level: level.value }); texts = [r.reason, ...r.warnings].filter(Boolean); go.disabled = false; } catch (e) { texts = [e.message]; go.disabled = mine === turn; }
    if (mine === turn) careful.replaceChildren(...texts.map((t) => el("p", { class: "careful" }, t)));
  };
  const take = (p, access) => { // this one is chosen
    path.value = p;
    if (!chosen) level.value = access || first;
    for (const b of list.querySelectorAll(".file-row")) b.setAttribute("aria-pressed", b.dataset.path === p);
    look();
  };
  const mark = (name) => { for (const b of side.children) b.setAttribute("aria-current", b.dataset.name === name); };
  const same = (a, b) => a === b || /^[A-Za-z]:/.test(a) && a.toLowerCase() === b.toLowerCase(), shared = (p) => app.info()?.folders.some((f) => same(f.path, p));
  const showRecent = () => {
    view++;
    mark("Recent");
    list.replaceChildren(el("div", { class: "crumbs" }, el("span", {}, "Folders you shared before")), ...recent.map((r) => el("div", { class: "pick" },
      recentRow(r, { "data-path": r.path, "aria-pressed": String(path.value === r.path), onclick: () => take(r.path, r.level), ondblclick: () => share() }, el("small", {}, shared(r.path) ? "Shared already" : LEVEL[r.level])),
      act("x", "Forget " + r.name, attempt(async () => { await app.api("POST", "folders/forget", { path: r.path }); recent = recent.filter((x) => x !== r); showRecent(); }), { class: "forget" }))),
      ...(recent.length ? [] : [el("p", { class: "hint" }, "None yet. Choose a place on the left.")]));
  };
  const open = async (p, name) => {
    const mine = ++view, had = path.value;
    mark(name);
    let r;
    try { r = await app.api("POST", "folders/browse", { path: p }); } catch (e) { if (mine === view) list.replaceChildren(el("p", { class: "problem" }, e.message)); return; }
    if (mine !== view || !box.isConnected) return;
    const steps = r.steps.flatMap((s, n) => [n > 0 && icon("chevron-right"), n < r.steps.length - 1 ? el("button", { type: "button", class: "bare", onclick: () => open(s.path) }, s.name) : el("strong", {}, s.name)]);
    list.replaceChildren(el("div", { class: "crumbs" }, ...steps), ...r.folders.map((f) => el("div", { class: "pick" },
      el("button", { type: "button", class: "file-row", title: f.path, "data-path": f.path, "aria-pressed": "false", onclick: () => take(f.path), ondblclick: () => open(f.path), onkeydown: (e) => { if (e.key === "ArrowRight") { e.preventDefault(); open(f.path); } } }, icon("folder"), el("span", {}, el("span", {}, f.name))),
      act("chevron-right", "Open " + f.name, () => open(f.path)))),
      ...(r.folders.length ? [] : [el("p", { class: "hint" }, "No folders in here.")]), ...(r.cut ? [el("p", { class: "hint" }, "Only the first " + r.folders.length + " are shown. For another one, type its path.")] : []));
    list.scrollTop = 0;
    if (path.value === had) take(r.path); // else you typed one meanwhile
  };
  const share = attempt(async () => {
    if (!path.value.trim()) { careful.replaceChildren(el("p", { class: "careful" }, "Choose a folder first.")); return path.focus(); }
    if (pick) { await pick(path.value.trim(), level.value); return box.close(); }
    const body = { path: path.value, level: level.value };
    if (!(await sure(body.path, body.level))) return;
    try { await app.api("POST", "chats/" + id + "/folders", body); } catch (x) {
      if (!x.confirm) throw x;
      if (!(await confirmed("Share this folder?", x.message, "Share it anyway"))) return;
      await app.api("POST", "chats/" + id + "/folders", { ...body, path: x.path || body.path, seen: x.path, confirmed: true });
    }
    box.close();
  });
  level.addEventListener("change", () => { chosen = true; look(); });
  path.addEventListener("change", look);
  const go = el("button", { class: "button main", type: "submit" }, pick ? "Choose" : "Share folder");
  path.addEventListener("input", () => { go.disabled = false; });
  const box = dialog({ title: pick ? "Choose a folder" : "Share a folder", cls: "share" }, el("div", { class: "finder" }, side, list),
    el("form", { class: "foot", onsubmit: share }, el("div", { class: "with-button" }, path, !pick && level), careful, el("div", { class: "with-button end" }, pick ? el("span", { class: "hint" }) : note, go)));
  look();
  attempt(async () => {
    const r = await app.api("GET", "folders");
    if (!box.isConnected) return;
    recent = r.recent;
    side.replaceChildren(...[{ name: "Recent", kind: "recent" }, ...r.places].map((p) => el("button", { type: "button", class: "file-row", "data-name": p.name, title: p.path, onclick: () => (p.kind === "recent" ? showRecent() : open(p.path, p.name)) }, icon(KINDS[p.kind]), el("span", {}, p.name))));
    const start = r.places.find((p) => p.name === "Documents") || r.places.at(-1);
    if (recent.length || !start) showRecent(); else open(start.path, start.name);
  })();
  path.focus();
  return box;
}
