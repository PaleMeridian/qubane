// Skills and memory: what the settings show of them, and how a chat gets at them.
import { el } from "/md.js";
import { icon } from "/icons.js";
import { app, attempt, confirmed, dialog, encoded, line, pop, say } from "/ui.js";

export const happened = new EventTarget(); // tells what is open that skills, memory or tasks have changed
export const live = (kind, draw) => { // a box that draws itself again when they change, for as long as it's on the page, or can be there again: the settings show one group at a time
  const box = el("div", { class: "library" });
  const again = () => { if (box.dataset.shown && !box.isConnected && !document.querySelector("dialog.settings")) return happened.removeEventListener(kind, again); box.replaceChildren(...draw().flat().filter(Boolean)); };
  happened.addEventListener(kind, again);
  requestAnimationFrame(() => { box.dataset.shown = "1"; });
  again();
  return box;
};
const replacing = async (work) => { // something with that name is there already
  try { return await work(false); } catch (e) {
    if (!e.confirm) throw e;
    if (!(await confirmed("Replace it?", e.message + " Everything in the old one is lost.", "Replace"))) return null;
    return work(true);
  }
};
const field = (label, control, hint) => el("label", { class: "row" }, el("span", {}, label), control, hint && el("small", {}, hint));

// ---------------------------------------------------------------- skills

const WHO = [["claude", "The model or you"], ["you", "Only you"], ["off", "Off"]];
// You can also change them in their folder, so they're read again when the settings open or you come back to this window.
async function readSkills() {
  if (!app.state?.settings) return;
  try {
    const { skills } = await app.api("GET", "skills");
    if (JSON.stringify(skills) === JSON.stringify(app.state.skills)) return;
    app.state.skills = skills;
    happened.dispatchEvent(new Event("skills"));
  } catch { /* the next time */ }
}
addEventListener("focus", readSkills);

async function addFiles(files) {
  if (!files.length) return;
  if (files.reduce((n, f) => n + f.size, 0) > 40 * 1048576) return say("A skill added here can be up to 40 MB. Put larger ones in the skills folder.");
  const sent = await Promise.all(files.map(async (f) => ({ path: f.webkitRelativePath || f.name, data: await encoded(f) })));
  const r = await replacing((replace) => app.api("POST", "skills", { files: sent, replace }));
  if (r) say("Added: " + r.names.join(", "));
}

export function skillsPanel() {
  readSkills();
  const one = el("input", { type: "file", accept: ".zip,.skill,.md", hidden: true, onchange: attempt(async () => { const files = [...one.files]; one.value = ""; await addFiles(files); }) });
  const folder = el("input", { type: "file", webkitdirectory: true, hidden: true, onchange: attempt(async () => { const files = [...folder.files]; folder.value = ""; await addFiles(files); }) });
  return el("div", {}, one, folder,
    el("div", { class: "buttons" }, el("button", { class: "button", type: "button", onclick: () => skillDialog() }, "New skill"),
      el("button", { class: "button", type: "button", "aria-haspopup": "true", onclick: (e) => pop(e.currentTarget, { title: "Add a skill" }, line("file", "A zip file or a SKILL.md", () => one.click()), line("folder", "A folder", () => folder.click())) }, "Add from files"),
      el("button", { class: "button", type: "button", onclick: attempt(async () => { const r = await app.api("POST", "skills/open", {}); if (!r.opened) say("The skills are in " + r.path); }) }, "Open folder")),
    live("skills", () => app.state.skills.length ? app.state.skills.map((s) => el("div", { class: "entry" },
      el("button", { class: "about", type: "button", onclick: attempt(() => skillDialog(s.name)) }, el("strong", {}, s.name), el("span", { class: "hint" }, s.about)),
      el("select", { "aria-label": "Who can start " + s.name, onchange: attempt((e) => app.api("PATCH", "skills/" + s.name, { auto: e.target.value })) }, ...WHO.map(([v, t]) => el("option", { value: v, selected: v === s.auto }, t)))))
      : [el("p", { class: "hint" }, "No skills yet.")]));
}

async function skillDialog(old) {
  const s = old ? await app.api("GET", "skills/" + old) : { name: "", about: "", text: "", files: [] };
  const name = el("input", { class: "field", value: s.name, required: true, maxlength: "64", placeholder: "weekly-report", spellcheck: "false" });
  const about = el("textarea", { class: "field short", required: true, maxlength: "1024", value: s.about, placeholder: "Writes the weekly report. Use it when the user asks for one." });
  const text = el("textarea", { class: "field code", required: true, value: s.text, spellcheck: "false" });
  const box = dialog({ title: old ? "Skill" : "New skill", cls: "wide-dialog" }, el("form", { class: "inside", onsubmit: attempt(async () => {
    const body = { name: name.value, about: about.value, text: text.value };
    const send = (seen) => app.api(old ? "PATCH" : "POST", "skills" + (old ? "/" + old : ""), { ...body, seen });
    try { await send(s.version); } catch (e) {
      if (e.status !== 412) throw e;
      if (!(await confirmed("Save over it?", e.message + " What was changed there is lost.", "Save", { danger: true }))) return;
      await send();
    }
    box.close();
  }) }, field("Name", name, "Type / and this name in a message to start it."), field("Description", about, "The model only sees this until the skill starts, and decides by it when to use the skill."), field("Instructions", text),
    s.files.length > 0 && el("p", { class: "hint" }, "Other files in it: " + s.files.slice(0, 30).join(", ") + (s.files.length > 30 ? " and " + (s.files.length - 30) + " more" : "") + ". Change them in the skills folder."),
    el("div", { class: "buttons" }, old && el("button", { class: "button warn", type: "button", onclick: attempt(async () => { if (!(await confirmed("Delete this skill?", "“" + old + "” is deleted with all its files.", "Delete", { danger: true }))) return; await app.api("DELETE", "skills/" + old); box.close(); }) }, "Delete"), el("span", { class: "space" }),
      el("button", { class: "button main", type: "submit" }, old ? "Save" : "Add skill"))));
  (old ? text : name).focus();
}

export function proposal(item, p, shown) { // a skill that the model wrote, in the conversation
  return el("div", { class: "ask" }, el("h3", {}, p.added ? "You added the skill " + p.names[0] : "The model wrote the skill " + p.names[0]), el("p", { class: "reason" }, p.about), shown,
    p.others.length > 0 && el("p", { class: "hint" }, "Other files in it: " + p.others.join(", ") + (p.more ? " and " + p.more + " more" : "")),
    !p.added && el("div", { class: "buttons" }, el("button", { class: "button main", type: "button", onclick: attempt(() => replacing((replace) => app.api("POST", "chats/" + app.chat.id + "/proposed/" + item.id, { replace }))) }, "Add skill")));
}

// The list that opens when you type / in the message box.
export function suggest(text, bar) {
  let list = null, at = 0, found = [], closed = "";
  const close = () => { list?.remove(); list = null; };
  const pick = (s) => { text.value = "/" + s.name + " "; closed = text.value; text.dispatchEvent(new Event("input")); close(); text.focus(); };
  const show = () => {
    const m = text.value.match(/^\/([a-z0-9-]*)$/i), c = app.info();
    found = m && text.value !== closed && !c?.tools_off.includes("skill") ? app.state.skills.filter((s) => s.auto !== "off" && s.name.includes(m[1].toLowerCase())).sort((a, b) => b.name.startsWith(m[1].toLowerCase()) - a.name.startsWith(m[1].toLowerCase())).slice(0, 8) : [];
    if (!m) closed = "";
    if (!found.length) return close();
    at = Math.min(at, found.length - 1);
    const rows = found.map((s, n) => el("button", { type: "button", role: "option", tabindex: "-1", "aria-selected": String(n === at), onpointerdown: (e) => { e.preventDefault(); pick(s); } }, el("strong", {}, "/" + s.name), el("span", { class: "hint" }, s.about)));
    if (!list) { list = el("div", { class: "suggest", role: "listbox", "aria-label": "Skills" }); bar.before(list); }
    list.replaceChildren(...rows);
    rows[at].scrollIntoView({ block: "nearest" });
  };
  text.addEventListener("input", () => { at = 0; show(); });
  text.addEventListener("blur", close);
  text.addEventListener("keydown", (e) => {
    if (!list || e.isComposing) return;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") { at = (at + (e.key === "ArrowDown" ? 1 : -1) + found.length) % found.length; show(); }
    else if (e.key === "Enter" && !e.shiftKey || e.key === "Tab") pick(found[at]);
    else if (e.key === "Escape") { closed = text.value; close(); }
    else return;
    e.preventDefault(); e.stopImmediatePropagation();
  });
  return () => { text.value = "/"; closed = ""; text.focus(); text.dispatchEvent(new Event("input")); };
}

// ---------------------------------------------------------------- memory

const full = (b) => b.size.toLocaleString() + " of " + b.most.toLocaleString() + " characters";
const listed = (names) => (names.length < 2 ? names.join("") : names.slice(0, -1).join(", ") + " and " + names.at(-1));
const where = (b) => (b.everywhere ? "Used in every chat" : !b.chats.length ? "Not in use" : "In " + listed([...b.titles.slice(0, 3).map((t) => "“" + t + "”"), b.titles.length > 3 && b.titles.length - 3 + " more"].filter(Boolean)));

export function remembers(c) { // what the brain at the top says: [its look, the buckets in words]
  const off = c.tools_off.includes("memory"), own = off ? [] : app.state.buckets.filter((b) => !b.everywhere && b.chats.includes(c.id)), all = off ? [] : app.state.buckets.filter((b) => b.everywhere);
  const names = (list) => listed(list.map((b) => b.name));
  return [own.length ? "own" : all.length ? "all" : "", off ? "“Use memory” is off for this chat" : own.length || all.length ? "Memory: " + names(own) + (own.length && all.length ? ", and " : "") + (all.length ? names(all) + " in every chat" : "") : "Connect memory"];
}

export function memoryPanel() {
  return el("div", {}, el("div", { class: "buttons" }, el("button", { class: "button", type: "button", onclick: () => bucketDialog() }, "New bucket")),
    live("buckets", () => app.state.buckets.length ? app.state.buckets.map((b) => el("div", { class: "entry" }, el("button", { class: "about", type: "button", onclick: attempt(() => bucketDialog(b.id)) }, el("strong", {}, b.name), el("span", { class: "hint" }, b.about), el("span", { class: "hint" }, full(b) + ". " + where(b)))))
      : [el("p", { class: "hint" }, "No memory buckets yet.")]));
}

const connect = (b, on) => app.api("POST", "chats/" + app.chat.id + "/memory/" + b.id, { on });
export function chatMemory() { // which buckets this chat uses
  const box = dialog({ title: "Memory for this chat", cls: "small" }, el("div", { class: "inside" }, live("buckets", () => [
    ...app.state.buckets.map((b) => el("div", { class: "entry" }, el("button", { class: "about", type: "button", onclick: attempt(() => bucketDialog(b.id)) }, el("strong", {}, b.name), el("span", { class: "hint" }, b.about || full(b)), !b.everywhere && b.chats.some((c) => c !== app.chat.id) && el("span", { class: "hint" }, where(b))),
      b.everywhere ? el("span", { class: "hint" }, "Every chat") : el("input", { type: "checkbox", role: "switch", checked: b.chats.includes(app.chat.id), "aria-label": "Use " + b.name, onchange: attempt(async (e) => {
        const to = e.target, on = to.checked;
        try { await connect(b, on); } catch (error) { to.checked = !on; throw error; }
      }) }))),
    !app.state.buckets.length && el("p", { class: "hint" }, "A memory bucket is a text that the model keeps between chats, for what you say it's for. It starts empty."),
    app.info()?.tools_off.includes("memory") && el("p", { class: "careful" }, "“Use memory” is off for this chat, under Tools."),
    el("button", { class: "button wide", type: "button", onclick: () => bucketDialog(null, true) }, icon("plus"), "New bucket")])));
  return box;
}

export async function bucketDialog(id, use = false) { // use: connect a new one to this chat at once
  let b = id ? await app.api("GET", "memory/" + id) : { name: "", about: "", most: 8000, text: "", everywhere: 0, earlier: [] };
  const name = el("input", { class: "field", value: b.name, required: true, maxlength: "40", placeholder: "My tools" });
  const about = el("input", { class: "field", value: b.about, maxlength: "500", placeholder: "How my tools and scripts really behave" });
  const most = el("input", { class: "field", type: "number", min: 200, max: 200000, required: true, value: b.most });
  const everywhere = el("input", { type: "checkbox", role: "switch", checked: !!b.everywhere });
  const text = el("textarea", { class: "field code", value: b.text, spellcheck: "false", placeholder: "Empty. The model fills it as it works." }), count = el("small", {});
  const tell = () => { const n = [...text.value].length; count.textContent = n.toLocaleString() + " of " + Number(most.value).toLocaleString() + " characters"; count.className = n > Number(most.value) ? "careful" : ""; };
  text.addEventListener("input", tell);
  most.addEventListener("input", tell);
  tell();
  const save = attempt(async () => {
    const values = { name: name.value, about: about.value, most: Number(most.value) };
    if (!id) {
      const made = await app.api("POST", "memory", values);
      if (everywhere.checked) await app.api("PATCH", "memory/" + made.id, { everywhere: true });
      else if (use) await connect({ id: made.id }, true);
    } else await app.api("PATCH", "memory/" + id, { ...values, everywhere: everywhere.checked, ...(text.value !== b.text ? { text: text.value, version: b.version } : {}) });
    box.close();
  });
  const day = (at) => new Date(at * 1000).toLocaleString(undefined, { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });
  const box = dialog({ title: id ? "Memory bucket" : "New memory bucket", cls: id ? "wide-dialog" : "small" }, el("form", { class: "inside", onsubmit: save },
    field("Name", name), field("What it's for", about, "The model only keeps what fits this."), field("Limit in characters", most, "About 4 characters are one token. The model has to shorten something when it's full."),
    id && !b.everywhere && el("p", { class: "note hint" }, where(app.state.buckets.find((x) => x.id === id) || { chats: [] }) + "."),
    id && el("label", { class: "row" }, el("span", {}, "What the model remembers"), text, count),
    el("label", { class: "switch" }, el("span", {}, "Use it in every chat", el("small", { class: "block" }, "Otherwise it's only in the chats you connect it to.")), everywhere),
    b.earlier.length > 0 && el("details", { class: "earlier" }, el("summary", {}, "Earlier versions"), ...b.earlier.map((t) => el("details", {}, el("summary", {}, day(t.at) + ", before " + (t.by === "you" ? "you" : "the model") + " changed it"), el("pre", { class: "output" }, t.text || "(empty)"),
      el("button", { class: "link", type: "button", onclick: attempt(async () => { b = await app.api("POST", "memory/" + id + "/restore/" + t.id, {}); text.value = b.text; tell(); say("Brought back."); }) }, "Bring this back")))),
    el("div", { class: "buttons" }, id && el("button", { class: "button warn", type: "button", onclick: attempt(async () => { if (!(await confirmed("Delete this memory?", "“" + b.name + "” and everything in it is deleted.", "Delete", { danger: true }))) return; await app.api("DELETE", "memory/" + id); box.close(); }) }, "Delete"), el("span", { class: "space" }),
      el("button", { class: "button main", type: "submit" }, id ? "Save" : "Make bucket"))));
  if (!id) name.focus();
}
