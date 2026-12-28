// The connections to models: connecting one, and everything that depends on which model a chat has.
import { el } from "/md.js";
import { app, attempt, confirmed, dialog, say } from "/ui.js";
import { happened, live } from "/library.js";

const ABOUT = { claude: "Uses your Claude subscription", chatgpt: "Uses your ChatGPT plan", grok: "Uses your Grok or X subscription", antigravity: "Gemini models, with your Google account", anthropic: "Claude models, paid by use, with a key", openai: "GPT models, paid by use, with a key" };
const KEYS = { anthropic: { from: "console.anthropic.com", start: "sk-ant-…" }, openai: { from: "platform.openai.com", start: "sk-…" } };
const CACHES = { anthropic: [["1h", "1 hour"], ["5m", "5 minutes"]], openai: [["30m", "30 minutes"], ["12h", "12 hours"]] }; // the usual time comes first
const PERIODS = [["day", "a day"], ["week", "a week"], ["month", "a month"]], NOW = { day: "today", week: "this week", month: "this month" }; // of spending limits
const dollars = (n) => "$" + (Number.isInteger(n) ? n : n.toFixed(2));
const EFFORTS = ["low", "medium", "high", "xhigh", "max"];

// ---------------------------------------------------------------- models

export const model = (id) => app.state.models.find((m) => m.id === id);
const plain = (id) => id.replace(/^(claude|chatgpt|grok|antigravity|anthropic|openai|other-[0-9a-f]{6}):/, "");
export const modelName = (id) => (model(id)?.name || plain(id)).replace(/^Claude /, "");
// With its connection, when another one has a model of the same name: one may be your plan and the other paid by use.
export const exactName = (id) => { const m = model(id), twin = m && app.state.models.some((o) => o.id !== id && o.name === m.name); return modelName(id) + (twin ? " (" + app.state.links.find((l) => l.id === m.link)?.name + ")" : ""); };
// How much a chat with this model can hold.
export const room = (c) => Math.min(app.state.settings.context_tokens, model(c.model)?.context || Infinity);
// The efforts it has, and the nearest one below when it doesn't have the wanted one.
export const effortsOf = (id) => model(id)?.efforts || EFFORTS;
export const nearest = (id, effort) => { const have = effortsOf(id); return have.filter((e) => EFFORTS.indexOf(e) <= EFFORTS.indexOf(effort)).pop() || have[0] || effort; };
// The choices of a menu. With more than one connection, each has a heading.
export function modelChoices(selected, extra = []) {
  const { models, links } = app.state, one = (m) => el("option", { value: m.id, selected: m.id === selected }, m.name.replace(/^Claude /, ""));
  const groups = links.map((l) => [l.name, models.filter((m) => m.link === l.id)]).filter(([, list]) => list.length);
  const lost = selected && !models.some((m) => m.id === selected) && !extra.some(([id]) => id === selected) ? [el("option", { value: selected, selected: true }, plain(selected) + " (not connected)")] : [];
  return [...lost, ...extra.map(([id, name]) => el("option", { value: id, selected: id === selected }, name)), ...(groups.length > 1 ? groups.map(([name, list]) => el("optgroup", { label: name }, ...list.map(one))) : models.map(one))];
}

// Who answers in a chat: Claude, ChatGPT, or with other services the model by its name.
const usual = () => ({ model: app.state.settings?.model || "" }); // outside of a chat: the model of new ones
export function who(c = app.info() || usual()) {
  if (!c || /claude|^(claude|anthropic):/i.test(c.model)) return "Claude";
  const l = app.state.links.find((x) => c.model.startsWith(x.id + ":"));
  return ["chatgpt", "openai"].includes(l?.id) ? "ChatGPT" : l?.id === "grok" ? "Grok" : l?.id === "antigravity" ? "Gemini" : modelName(c.model).split("/").pop();
}
// One of Qubane's own texts, with the right name in it. Never for what you or a model wrote.
export const namedUsual = (text) => named(text, usual());
export const named = (text, c) => { const name = who(c); return name === "Claude" ? text : text.replace(/\bClaude\b(?! Code)/g, () => name); };
const COMPANY = { chatgpt: "OpenAI", openai: "OpenAI", grok: "xAI", antigravity: "Google" };
const SIGNED = ["claude", "chatgpt", "grok", "antigravity"]; // those that you sign in to
export const company = (c) => { const l = app.state.links.find((x) => x.id === model(c.model)?.link); return l?.other ? l.name : COMPANY[l?.id] || "Anthropic"; };

// ---------------------------------------------------------------- connecting

let steps = null, came = true; // what stands below a connection while you sign in, and whether a page opened
async function signIn(id, body = {}) { // the window has to open at once, or the browser blocks it
  const there = open("about:blank", "_blank");
  try {
    const { url } = await app.api("POST", "links/" + id + "/sign-in", body);
    came = !!url;
    if (url && there) { there.opener = null; there.location = url; } else { there?.close(); if (url) location.assign(url); }
  } catch (e) { there?.close(); throw e; }
}

const SIZE = { claude: 240, antigravity: 180 }; // MB
function programSteps(l) { // while you sign in to a company's own program, such as Claude Code
  const s = l.signing;
  if (s.step === "waiting" && steps?.url === s.url) { // a code that you're typing stays
    const had = steps.node.contains(document.activeElement) && document.activeElement;
    if (had) setTimeout(() => had.focus());
    return steps.node;
  }
  const code = el("input", { class: "field", autocomplete: "off", spellcheck: "false", "aria-label": "Code", placeholder: "Code from the page" });
  const stop = el("button", { class: "link", type: "button", onclick: attempt(() => app.api("DELETE", "links/" + l.id + "/sign-in")) }, "Cancel");
  if (s.step === "failed") return el("p", { class: "problem" }, s.problem);
  if (s.step === "getting") return el("p", { class: "hint" }, "Getting " + l.name + ". That's about " + SIZE[l.id] + " MB, once. ", stop);
  if (s.step === "opening") return el("p", { class: "hint" }, "Starting " + l.name + "… ", stop);
  const open = (text) => el("a", { class: "link", href: s.url, target: "_blank", rel: "noreferrer noopener" }, text);
  steps = { url: s.url, node: el("div", { class: "signing" }, came ? el("p", {}, "Sign in on the page that opened, and you're done. ", open("Open it again"), " ", stop) : el("p", {}, l.name + " is ready. ", open("Open the sign-in page"), " ", stop),
    l.id === "claude" && el("details", {}, el("summary", {}, "The page shows a code"), el("form", { class: "with-button", onsubmit: attempt(async () => { await app.api("POST", "links/claude/code", { code: code.value }); code.value = ""; }) }, code, el("button", { class: "button", type: "submit" }, "Send")))) };
  return steps.node;
}

function grokSteps(l) { // while you sign in to Grok
  const s = l.signing;
  if (s.step === "failed") return el("p", { class: "problem" }, s.problem);
  return el("div", { class: "signing" }, el("p", {}, "Allow it on xAI's page. The code there has to be ", el("strong", { class: "code" }, s.code), ". ", el("a", { class: "link", href: s.url, target: "_blank", rel: "noreferrer noopener" }, "Open it again"), " ",
    el("button", { class: "link", type: "button", onclick: attempt(() => app.api("DELETE", "links/grok/sign-in")) }, "Cancel")));
}

// Adding or changing a key. l: the connection, or nothing for a new service that works like Anthropic's or OpenAI's.
function keyDialog(l) {
  const about = KEYS[l?.id], saved = l && (about ? app.state.settings[l.id + "_key_set"] : l.key), other = !about;
  const key = el("input", { class: "field", type: "password", autocomplete: "off", placeholder: saved ? "Saved. Type a new one to change it" : about?.start || "" });
  const name = el("input", { class: "field", value: l?.name || "", autocomplete: "off", maxlength: "60" });
  const url = el("input", { class: "field", value: l?.account || "", placeholder: "https://", spellcheck: "false", autocomplete: "off" });
  const kind = el("select", { class: "field" }, ...[["anthropic", "Anthropic"], ["openai", "OpenAI"]].map(([id, text]) => el("option", { value: id, selected: id === l?.other }, text)));
  const hint = el("small", {}), tell = () => { hint.textContent = kind.value === "openai" ? "Any server with OpenAI's Responses or Chat Completions API, such as OpenRouter, Ollama, LM Studio or vLLM." : "It needs the Messages API, as OpenRouter and most Claude proxies have."; };
  const cache = el("select", { class: "field" }), lasts = () => { const of = l?.id in KEYS ? l.id : kind.value; cache.replaceChildren(...CACHES[of].map(([id, text]) => el("option", { value: id, selected: id === l?.cache }, text))); };
  kind.addEventListener("change", () => { tell(); lasts(); }); tell(); lasts();
  const size = el("input", { class: "field", type: "number", min: "1000", max: "10000000", step: "1", value: l?.context || "", placeholder: "What the service says" });
  const most = el("input", { type: "number", min: "0.01", max: "1000000", step: "0.01", value: l?.limit?.dollars || "", placeholder: "None", "aria-label": "Spending limit in dollars" });
  const every = el("select", { "aria-label": "For how long the limit is" }, ...PERIODS.map(([id, text]) => el("option", { value: id, selected: id === l?.limit?.every }, text)));
  const limited = about && !l.account; // at another address the prices aren't known
  const result = el("p", { class: "problem", role: "status", hidden: true });
  const done = l?.connected ? "Save" : "Connect", go = el("button", { class: "button main", type: "submit" }, done);
  const row = (label, control, small) => el("label", { class: "row" }, el("span", {}, label), control, small && (small.nodeType ? small : el("small", {}, small)));
  const box = dialog({ title: l?.name || "Add another service", cls: "small" }, el("form", { class: "inside", onsubmit: async (e) => {
    e.preventDefault();
    go.disabled = true; go.textContent = "Trying…"; result.hidden = true;
    try {
      app.took(await (about ? app.api("POST", "links/" + l.id, { key: key.value, cache: cache.value, ...(limited && { limit: most.value ? Number(most.value) : null, every: every.value }) }) : app.api("POST", "services" + (l ? "/" + l.id : ""), { kind: kind.value, name: name.value, url: url.value, key: key.value, cache: cache.value, context: size.value ? Number(size.value) : null })));
      happened.dispatchEvent(new Event("links")); box.close(); say((about ? l.name : name.value.trim() || "The service") + (l?.connected ? " is saved." : " is connected."));
    } catch (error) { result.textContent = error.message; result.hidden = false; }
    go.disabled = false; go.textContent = done;
  } }, other && row("Address", url), other && row("Works like", kind, hint),
    row("Key", key, about ? "You make one at " + about.from + ". It stays outside the containers, so no model sees it." : "Leave it empty if the service needs none."),
    row("Keep chats cached for", cache, "After that, your next message pays the full price for the whole chat. The longer time costs a bit more for each new message."),
    limited && row("Spending limit", el("span", { class: "limit" }, "$", most, every), "Qubane counts what it uses, at list prices. When the limit is reached, replies that are already running still finish."),
    other && row("Context size in tokens", size, "Before a chat gets longer, it's summarized. In Ollama, set the context length to 32,000 or more first: it often starts with 4,096, which is too little here."),
    other && row("Name", name, l ? "" : "For your lists of models. If you leave it empty, it's the address."),
    result, el("div", { class: "buttons" }, (saved || l && other) && el("button", { class: "button warn", type: "button", onclick: attempt(async () => { if (await leave(l)) box.close(); }) }, "Remove"), el("span", { class: "space" }), go)));
  (other && !l ? url : key).focus();
}

async function leave(l) {
  const signed = SIGNED.includes(l.id);
  if (!(await confirmed(signed ? "Sign out of " + l.name + "?" : l.other ? "Remove " + l.name + "?" : "Remove this key?", "Chats with its models stay, but can't go on until you choose another model" + (l.other ? "." : " or connect it again."), signed ? "Sign out" : "Remove"))) return false;
  const r = await app.api("DELETE", "links/" + l.id);
  app.took(r);
  happened.dispatchEvent(new Event("links"));
  if (r.said) say(r.said);
  return true;
}

const models = (n) => n + (n === 1 ? " model" : " models");
export function linksPanel() {
  return live("links", () => [...app.state.links.map((l) => {
    const signed = SIGNED.includes(l.id), state = [l.other && l.account.replace(/^https?:\/\//, "") !== l.name ? l.account.replace(/^https?:\/\//, "") : !l.other && l.account, l.models && models(l.models), ["anthropic", "openai"].includes(l.id) && "paid by use", l.limit && "$" + (l.limit.until * 1000 > Date.now() ? l.limit.spent : 0).toFixed(2) + " of " + dollars(l.limit.dollars) + " " + NOW[l.limit.every], l.other && "works like " + (l.other === "openai" ? "OpenAI" : "Anthropic")].filter(Boolean).join(", ");
    return el("div", { class: "connection" }, el("div", { class: "entry" },
      el("div", { class: "about" }, el("strong", {}, l.name), el("span", { class: "hint" }, l.connected ? state || "Connected" : ABOUT[l.id])),
      l.connected ? (signed ? el("button", { class: "button small", type: "button", onclick: attempt(() => leave(l)) }, "Sign out") : el("button", { class: "button small", type: "button", onclick: () => keyDialog(l) }, "Edit"))
        : !(l.signing && l.signing.step !== "failed") && el("button", { class: "button small", type: "button", onclick: signed ? attempt(() => signIn(l.id)) : () => keyDialog(l) }, signed ? "Sign in" : "Add key")),
    l.before && el("p", { class: "hint" }, "Last time: " + l.before + ". ", el("button", { class: "link", type: "button", onclick: attempt(() => signIn("chatgpt", { other: true })) }, "Use another account")),
    l.signing && (l.id === "grok" ? grokSteps(l) : programSteps(l)), l.connected && l.problem && el("p", { class: "problem" }, l.problem));
  }), el("div", { class: "connection" }, el("div", { class: "entry" }, el("div", { class: "about" }, el("strong", {}, "Another service"), el("span", { class: "hint" }, "Works like Anthropic's or OpenAI's API, such as OpenRouter or your own server")),
    el("button", { class: "button small", type: "button", onclick: () => keyDialog() }, "Add")))]);
}
