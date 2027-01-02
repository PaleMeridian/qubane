// Small parts the whole page uses: icon buttons and their labels, menus, dialogs and short messages.
import { el } from "/md.js";
import { icon } from "/icons.js";

export const app = {}; // what the main page lends to the other files: api, state, chat and so on
const $ = (id) => document.getElementById(id);

export class Problem extends Error {
  constructor(text, status, confirm) { super(text); this.status = status; this.confirm = confirm; }
}

// A button that is only an icon. Its name shows when you point at it.
export const act = (name, label, onclick, more = {}) => el("button", { type: "button", "aria-label": label, "data-tip": label, onclick, ...more, class: "icon " + (more.class || "") }, icon(name));

// ---------------------------------------------------------------- the names of icon buttons

let tip = null, tipped = null, soon = null, hidden = 0;
function hideTip() {
  clearTimeout(soon);
  if (tipped && tip?.matches(":popover-open")) { tip.hidePopover(); hidden = performance.now(); }
  tipped = null;
}
function showTip(target) {
  if (!target.isConnected || !target.dataset.tip || target.getAttribute("aria-expanded") === "true") return;
  if (!tip) { tip = el("div", { id: "tip", popover: "manual", "aria-hidden": "true" }); document.body.append(tip); }
  tip.textContent = target.dataset.tip;
  tip.showPopover();
  const r = target.getBoundingClientRect(), w = tip.offsetWidth, h = tip.offsetHeight, above = r.top - h - 6;
  tip.style.left = Math.max(6, Math.min(innerWidth - w - 6, r.left + r.width / 2 - w / 2)) + "px";
  tip.style.top = (above > 4 ? above : r.bottom + 6) + "px";
}
function over(target, wait) {
  if (target === tipped) return;
  hideTip();
  if (!target) return;
  tipped = target;
  soon = setTimeout(() => showTip(target), performance.now() - hidden < 300 ? 0 : wait);
}
document.addEventListener("pointerover", (e) => { if (e.pointerType !== "touch") over(e.target.closest?.("[data-tip]"), 500); });
document.addEventListener("focusin", (e) => { if (e.target.matches?.("[data-tip]:focus-visible")) over(e.target, 500); });
for (const name of ["pointerdown", "keydown", "focusout", "wheel"]) document.addEventListener(name, hideTip, { passive: true });
document.documentElement.addEventListener("pointerleave", hideTip);

// ---------------------------------------------------------------- menus

let last = null; // the button whose menu was just closed, by the click that would open it again
export const menuOpen = () => !!document.querySelector(".pop:popover-open");

// at: the button. near: what to line up with, when that isn't the button itself. up: above it. end: its right side lines up.
export function pop(at, { title, cls = "", near = at, up = false, end = false }, ...content) {
  if (last && last.at === at && performance.now() - last.time < 300) { last = null; return null; }
  hideTip();
  const box = el("div", { class: "pop " + cls, popover: "auto", tabindex: "-1", role: "dialog", "aria-label": title }, title && el("strong", { class: "heading" }, title), ...content);
  (at.closest("dialog") || document.body).append(box);
  at.setAttribute("aria-expanded", "true");
  const r = near.getBoundingClientRect(), stop = new AbortController();
  box.addEventListener("beforetoggle", (e) => { if (e.newState === "closed") { last = { at, time: performance.now() }; at.removeAttribute("aria-expanded"); stop.abort(); } });
  box.addEventListener("toggle", (e) => { if (e.newState === "closed") box.remove(); });
  box.addEventListener("keydown", (e) => {
    if (e.key !== "ArrowDown" && e.key !== "ArrowUp" || !e.target.matches("button, input[type=checkbox], div")) return;
    const all = [...box.querySelectorAll("button, input[type=checkbox]")].filter((b) => !b.disabled), now = all.indexOf(document.activeElement);
    e.preventDefault();
    all[(now + (e.key === "ArrowDown" ? 1 : now < 0 ? 0 : -1) + all.length) % all.length]?.focus();
  });
  addEventListener("resize", () => box.hidePopover(), { signal: stop.signal });
  box.showPopover();
  box.place = () => {
    const w = box.offsetWidth, room = up ? r.top - 16 : innerHeight - r.bottom - 16;
    box.style.maxHeight = Math.max(120, Math.min(up ? 560 : 800, room)) + "px";
    box.style.left = Math.max(8, Math.min(innerWidth - w - 8, end ? r.right - w : r.left)) + "px";
    if (up) box.style.bottom = innerHeight - r.top + 8 + "px"; else box.style.top = r.bottom + 6 + "px";
  };
  box.place();
  box.focus({ preventScroll: true });
  return box;
}
// One line of a menu. It closes the menu first.
export const line = (name, text, onclick, more = {}) => el("button", { type: "button", ...more, class: "line-item " + (more.class || ""), onclick: (e) => { e.currentTarget.closest(".pop")?.hidePopover(); onclick(e); } }, name && icon(name), el("span", {}, text));
export const toggle = (label, checked, onchange, about) => el("label", { class: "switch", title: about }, el("span", {}, label), el("input", { type: "checkbox", role: "switch", checked, onchange }));

// ---------------------------------------------------------------- dialogs

export function dialog({ title, cls = "" }, ...content) {
  const close = act("x", "Close", () => box.close());
  delete close.dataset.tip;
  const box = el("dialog", { class: cls, "aria-label": title, onclose: () => box.remove() }, title && el("header", {}, el("h2", {}, title), close), ...content);
  let down = null, typed = false;
  const since = performance.now();
  box.addEventListener("input", (e) => { typed = typed || !!e.target.closest("form"); });
  box.addEventListener("pointerdown", (e) => { down = e.target; });
  box.addEventListener("click", (e) => { // beside it. Not when only the end of a drag was there
    if (e.target !== box || down !== box || typed && !cls.includes("settings")) return; // what you typed in a form isn't thrown away by a slip
    if (performance.now() - since < 500) return; // the second half of a double click on what opened it
    const r = box.getBoundingClientRect();
    if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) box.close();
  });
  document.body.append(box);
  box.showModal();
  return box;
}
export function confirmed(title, text, action, { extra, danger } = {}) {
  return new Promise((done) => {
    const box = dialog({ title, cls: "small" }, el("div", { class: "inside" }, el("p", {}, text), extra,
      el("div", { class: "buttons" }, el("button", { class: "button", type: "button", onclick: () => box.close() }, "Cancel"), el("button", { class: "button main" + (danger ? " danger" : ""), type: "button", onclick: () => box.close("yes") }, action))));
    box.addEventListener("close", () => done(box.returnValue === "yes"));
    box.querySelector(".buttons .main").focus();
  });
}
// Asks for a name. save(name) may refuse it by throwing.
export function askName(title, value, action, save, ...more) {
  const field = el("input", { class: "field", value, maxlength: "120", "aria-label": "Name", required: true });
  const box = dialog({ title, cls: "small" }, el("form", { class: "inside", onsubmit: attempt(async () => { if (!field.value.trim()) return; await save(field.value.trim()); box.close(); }) }, field, el("button", { class: "button wide main", type: "submit" }, action), ...more));
  field.select();
  return box;
}

// ---------------------------------------------------------------- short messages

export function say(text, action) {
  const all = $("messages");
  const box = el("div", {}, el("span", {}, text), action && el("button", { type: "button", onclick: () => { box.remove(); action.do(); } }, action.name));
  all.append(box);
  if (all.showPopover) { if (all.matches(":popover-open")) all.hidePopover(); all.showPopover(); } // again, to be above a dialog
  setTimeout(() => { box.remove(); if (!all.firstChild) all.hidePopover?.(); }, text.length > 80 || action ? 12000 : 5000);
}
export const attempt = (work) => async (event) => {
  event?.preventDefault?.();
  const button = event?.submitter || event?.currentTarget;
  const had = document.activeElement === button; // a disabled button loses the keyboard
  if (button instanceof HTMLButtonElement) button.disabled = true;
  try { return await work(event); } catch (e) { say(e.message); if (!(e instanceof Problem)) throw e; } finally { if (button instanceof HTMLButtonElement) { button.disabled = false; if (had && document.activeElement === document.body && button.isConnected) button.focus({ preventScroll: true }); } }
};
export const encoded = (file) => new Promise((done, fail) => {
  const r = new FileReader();
  r.onload = () => done(r.result.slice(r.result.indexOf(",") + 1));
  r.onerror = () => fail(new Problem("A file could not be read: " + file.name));
  r.readAsDataURL(file);
});
// A number that is found by itself as long as the field is empty. save gets 0 for that.
export const amount = (usual, min, max, save, now) => el("input", { type: "number", min, max, step: min === 1 ? 1 : "any", value: now || "", placeholder: "Auto: " + Math.round(usual * 10) / 10,
  onchange: (e) => { if (e.target.checkValidity()) save(Number(e.target.value)); else e.target.reportValidity(); } });
export const size = (mb) => (mb >= 1024 ? (mb / 1024).toFixed(1) + " GB" : Math.round(mb) + " MB");

// What this browser remembers for the page, and what only this tab does.
const kept = (where) => ({
  get(name) { try { return window[where].getItem(name); } catch { return null; } },
  set(name, value) { try { value ? window[where].setItem(name, value) : window[where].removeItem(name); } catch { /* private window */ } },
});
export const store = kept("localStorage"), tab = kept("sessionStorage");

export async function* messages(response) { // an answer that goes on: one JSON object per line
  let rest = "";
  for await (const text of response.body.pipeThrough(new TextDecoderStream())) {
    const lines = (rest + text).split("\n");
    rest = lines.pop();
    for (const line of lines) yield JSON.parse(line);
  }
}

// Follows a stream only while you can see what it's for: a browser allows six connections for all windows of Qubane together.
export async function whileSeen(node, stop, run) {
  let now = null, wake = null;
  const seen = () => !document.hidden && node.checkVisibility({ visibilityProperty: true }), look = () => (seen() ? wake?.() : now?.abort());
  const eye = new MutationObserver(look), ended = () => { now?.abort(); wake?.(); };
  for (const part of [node.closest(".pane"), document.getElementById("view")]) if (part) eye.observe(part, { attributes: true, attributeFilter: ["class", "hidden"] });
  document.addEventListener("visibilitychange", look);
  stop.addEventListener("abort", ended);
  try {
    for (;;) {
      if (!seen()) await new Promise((done) => { wake = done; });
      wake = null;
      stop.throwIfAborted();
      now = new AbortController();
      try { return await run(now.signal); } catch (e) { if (stop.aborted || !now.signal.aborted) throw e; }
    }
  } finally {
    eye.disconnect();
    document.removeEventListener("visibilitychange", look);
    stop.removeEventListener("abort", ended);
  }
}
