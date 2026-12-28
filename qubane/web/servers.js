// MCP servers: what the settings show of them, which ones a chat uses, and the question before one changes something.
import { named } from "/links.js";
import { el } from "/md.js";
import { act, app, attempt, confirmed, dialog, say, toggle } from "/ui.js";
import { happened } from "/library.js";

const RULES = [["allow", "Allowed"], ["ask", "Ask first"], ["off", "Off"]];
const field = (label, control, hint) => el("label", { class: "row" }, el("span", {}, label), control, hint && el("small", {}, hint));
const live = (draw) => { // draws itself again when something about the servers changes, for as long as it's on the page
  const box = el("div", { class: "library" });
  const again = () => { if (box.dataset.shown && !box.isConnected) return happened.removeEventListener("servers", again); box.replaceChildren(...draw().flat().filter(Boolean)); };
  happened.addEventListener("servers", again);
  requestAnimationFrame(() => { box.dataset.shown = "1"; });
  again();
  return box;
};
const one = (id) => app.state.servers.find((s) => s.id === id);
const counted = (n) => n + (n === 1 ? " tool" : " tools");
const kind = (s) => (s.kind === "online" ? "Online" : "Runs in the container");
const status = (s) => (s.looking ? "Connecting…" : s.sign_in ? "Sign in to use it" : s.problem ? "Doesn't work: " + s.problem.split("\n").filter((t) => t.trim()).pop().slice(0, 160) : s.tools.length ? counted(s.tools.filter((t) => t.rule !== "off").length) : "No tools");

async function signIn(s) { // the window has to open at once, or the browser blocks it
  const there = open("about:blank", "_blank");
  try {
    const { url } = await app.api("POST", "servers/" + s.id + "/sign-in", {});
    if (there) { there.opener = null; there.location = url; } else location.assign(url);
  } catch (e) { there?.close(); throw e; }
}

export function serversPanel() {
  return el("div", {}, el("div", { class: "buttons" }, el("button", { class: "button", type: "button", onclick: () => serverDialog() }, "Add a server"), el("button", { class: "button", type: "button", onclick: pasteDialog }, "Paste settings")),
    live(() => (app.state.servers.length ? app.state.servers.map((s) => el("div", { class: "entry" },
      el("button", { class: "about", type: "button", onclick: () => serverDialog(s.id) }, el("strong", {}, s.name), el("span", { class: "hint" }, kind(s) + ". " + status(s))),
      s.sign_in && el("button", { class: "button small", type: "button", onclick: attempt(() => signIn(s)) }, "Sign in")))
      : [el("p", { class: "hint" }, "No servers yet.")])));
}

function pasteDialog() {
  const text = el("textarea", { class: "field code", required: true, spellcheck: "false", placeholder: '{\n  "mcpServers": {\n    "github": { "url": "https://api.githubcopilot.com/mcp/" }\n  }\n}' });
  const box = dialog({ title: "Paste settings" }, el("form", { class: "inside", onsubmit: attempt(async () => {
    const { ids } = await app.api("POST", "servers/paste", { text: text.value });
    box.close();
    if (ids.length === 1) serverDialog(ids[0]); else say("Added " + ids.length + " servers.");
  }) }, field("Settings from the server's own page", text, "Many servers show a piece of JSON for Claude or another program. It works here as well."),
    el("div", { class: "buttons" }, el("button", { class: "button main", type: "submit" }, "Add"))));
  text.focus();
}

function secretRow(name = "", saved = false) { // a header or a variable. What is saved never comes back to the page
  const key = el("input", { class: "field", value: name, placeholder: "Name", spellcheck: "false", autocomplete: "off", "aria-label": "Name" });
  const value = el("input", { class: "field", type: "password", placeholder: saved ? "Saved" : "Value", autocomplete: "off", "aria-label": "Value" });
  const row = el("div", { class: "secret" }, key, value, act("x", "Remove", () => row.remove()));
  row.read = () => [key.value.trim(), value.value || (saved && key.value.trim() === name ? null : "")];
  return row;
}

export function serverDialog(id) {
  const s = id ? one(id) : { name: "", kind: "online", address: "", names: [], always: false, client: "", tools: [] };
  if (!s) return;
  const name = el("input", { class: "field", value: s.name, required: true, maxlength: "40", placeholder: "GitHub" });
  const where = el("select", { class: "field" }, ...[["online", "Online, at an address"], ["local", "A program in the chat's container"]].map(([v, t]) => el("option", { value: v, selected: v === s.kind }, t)));
  const address = el("input", { class: "field", value: s.address, required: true, spellcheck: "false", autocomplete: "off" });
  const client = el("input", { class: "field", value: s.client, spellcheck: "false", autocomplete: "off" }), secret = el("input", { class: "field", type: "password", autocomplete: "off", placeholder: s.client ? "Saved" : "" });
  const always = el("input", { type: "checkbox", role: "switch", checked: s.always });
  const label = el("span", {}), hint = el("small", {}), what = el("span", {}), rows = el("div", { class: "secrets" }, ...s.names.map((n) => secretRow(n, true))), about = el("small", { class: "block" });
  const own = el("details", { class: "earlier", open: !!s.client }, el("summary", {}, "Sign-in with your own client ID"), field("Client ID", client, "Only for services that ask you to register an app first. Give them this address to come back to: http://localhost:" + location.port + "/signed-in"), field("Client secret", secret));
  const turn = () => {
    const online = where.value === "online";
    label.textContent = online ? "Address" : "Command";
    address.placeholder = online ? "https://api.githubcopilot.com/mcp/" : "npx -y @modelcontextprotocol/server-memory";
    hint.textContent = online ? "Qubane connects to it from outside the container." : "It runs in each chat that uses it, and can reach only what that chat can.";
    what.textContent = online ? "Headers" : "Variables";
    about.textContent = online ? "Such as Authorization, with the value Bearer and your key. They stay outside the container, so Claude never sees them. Leave this empty for servers with a sign-in." : "Claude could read these, and also run the program itself, because it's in the same container. So here, “Ask first” is no real barrier.";
    own.hidden = !online;
  };
  where.addEventListener("change", turn);
  turn();
  const save = attempt(async () => {
    const body = { name: name.value, kind: where.value, address: address.value, always: always.checked, client: where.value === "online" ? client.value : "", secrets: Object.fromEntries([...rows.children].map((r) => r.read()).filter(([k]) => k)) };
    if (secret.value) body.client_secret = secret.value;
    const r = await app.api(id ? "PATCH" : "POST", "servers" + (id ? "/" + id : ""), body);
    box.close();
    if (!id) serverDialog(r.id); // its tools come in there
  });
  const tools = () => {
    const now = one(id);
    if (!now) return [];
    const rule = (t) => el("select", { "aria-label": "What Claude may do with " + t.name, onchange: attempt((e) => app.api("PATCH", "servers/" + id, { rules: { ...Object.fromEntries(one(id).tools.map((x) => [x.name, x.rule])), [t.name]: e.target.value } })) }, ...RULES.map(([v, n]) => el("option", { value: v, selected: v === t.rule }, n)));
    return [el("div", { class: "head" }, el("strong", {}, now.looking ? "Connecting…" : now.sign_in ? "It wants you to sign in" : now.problem ? "It doesn't work" : counted(now.tools.length)), el("span", { class: "space" }),
      now.sign_in ? el("button", { class: "button small main", type: "button", onclick: attempt(() => signIn(now)) }, "Sign in") : now.signed_in && el("button", { class: "button small", type: "button", onclick: attempt(() => app.api("POST", "servers/" + id + "/sign-out", {})) }, "Sign out"),
      !now.looking && el("button", { class: "button small", type: "button", onclick: attempt(() => app.api("POST", "servers/" + id + "/look", {})) }, now.problem ? "Try again" : "Refresh")),
    !now.looking && now.problem && el("p", { class: "problem said" }, now.problem),
    now.looking && now.kind === "local" && el("p", { class: "hint" }, "The first time, it may have to be downloaded."),
    ...now.tools.map((t) => el("div", { class: "entry" }, el("div", { class: "about", title: t.about }, el("strong", {}, t.name), el("span", { class: "hint" }, t.about)), rule(t)))];
  };
  const box = dialog({ title: id ? s.name : "Add an MCP server", cls: id ? "wide-dialog" : "" }, el("form", { class: "inside", onsubmit: save },
    id && el("div", { class: "server-tools" }, live(tools)),
    el("div", { class: "pair" }, field("Name", name), field("Kind", where)), el("label", { class: "row" }, label, address, hint),
    el("div", { class: "row" }, what, rows, el("button", { class: "link", type: "button", onclick: () => { const r = secretRow(); rows.append(r); r.firstChild.focus(); } }, "Add one"), about), own,
    el("label", { class: "switch" }, el("span", {}, "On in new chats", el("small", { class: "block" }, "Otherwise you switch it on in a chat, under Tools.")), always),
    el("div", { class: "buttons" }, id && el("button", { class: "button warn", type: "button", onclick: attempt(async () => { if (!(await confirmed("Remove this server?", "“" + s.name + "” is removed from all chats, and its sign-in and keys are forgotten.", "Remove", { danger: true }))) return; await app.api("DELETE", "servers/" + id); box.close(); }) }, "Remove"), el("span", { class: "space" }),
      el("button", { class: "button main", type: "submit" }, id ? "Save" : "Add server"))));
  if (!id) name.focus();
}

export function chatServers(c) { // under the tools of a chat
  const use = (s) => attempt(async (e) => {
    const box = e.target;
    try { await app.api("POST", "chats/" + c.id + "/servers/" + s.id, { on: box.checked }); } catch (error) { box.checked = !box.checked; throw error; }
  });
  return !app.state.servers.length ? [] : [el("hr"), el("strong", { class: "heading" }, "MCP servers"), ...app.state.servers.map((s) => toggle(s.name, c.servers.includes(s.id), use(s), kind(s) + ". " + status(s) + (c.offline && s.kind === "online" ? ". It can't be used while the internet is off." : "")))];
}

export function permitCard(item, d) { // before a tool that may change something
  const note = el("input", { class: "field", placeholder: named("Add a note for Claude (optional)"), "aria-label": named("Note for Claude") });
  const reply = (how) => attempt(() => app.api("POST", "chats/" + app.chat.id + "/permit/" + item.id, { how, message: note.value }));
  const given = Object.entries(d.input?.arguments || {});
  return el("div", { class: "ask" }, el("h3", {}, named("May Claude use ") + d.tool + " in " + d.server + "?"),
    given.length > 0 && el("dl", { class: "given" }, ...given.flatMap(([k, v]) => [el("dt", {}, k), el("dd", {}, typeof v === "string" ? v : Array.isArray(v) && v.every((x) => typeof x === "string") ? v.join("\n") : JSON.stringify(v, null, 1))])), note,
    el("div", { class: "buttons" }, el("button", { class: "button main", type: "button", onclick: reply("once") }, "Allow"), el("button", { class: "button", type: "button", onclick: reply("chat") }, "Allow in this chat"), el("button", { class: "button", type: "button", onclick: reply("no") }, "Don't allow")));
}
