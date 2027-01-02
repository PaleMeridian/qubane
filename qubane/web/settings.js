// The settings, in groups, with a search over all of them.
import { el } from "/md.js";
import { icon } from "/icons.js";
import { amount, app, attempt, dialog, say } from "/ui.js";
import { happened, memoryPanel, skillsPanel } from "/library.js";
import { serversPanel } from "/servers.js";
import { lateness } from "/tasks.js";
import { levels, linksPanel, exactName, modelChoices } from "/links.js";

const WINDOWS = { five_hour: "5 hours", seven_day: "Week", seven_day_opus: "Week, Opus", seven_day_sonnet: "Week, Sonnet", overage: "Extra usage", month: "Month" };
function usagePanel() { // the limits of your plans
  const rest = el("div", { class: "usage" }), near = (s) => { const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60); return d ? d + " d " + h + " h" : h ? h + " h " + m + " min" : m + " min"; };
  const plan = ({ id, name, windows, problem }, now) => {
    const names = Object.keys(windows).sort((a, b) => (a === "five_hour" ? -1 : b === "five_hour" ? 1 : a.localeCompare(b)));
    const cards = names.map((n) => {
      const w = windows[n], over = w.resets_at && w.resets_at < now, part = over ? 0 : w.utilization, percent = part === null ? null : Math.round(part * 100);
      const when = w.resets_at && new Date(w.resets_at * 1000).toLocaleString(undefined, { weekday: "short", hour: "numeric", minute: "2-digit" });
      return el("div", { class: "disk" }, el("span", {}, WINDOWS[n] || n.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase())), el("span", { class: "hint" }, percent === null ? "Not known" : percent + "% used"), el("progress", { max: 100, value: percent || 0, class: percent >= 90 ? "full" : "", "aria-label": name + ", " + (WINDOWS[n] || n) }),
        el("span", { class: "hint" }, over ? "Started again " + when : when ? "Starts again in " + near(w.resets_at - now) + ", " + when : ""));
    });
    const old = now - Math.max(0, ...names.map((n) => windows[n].updated || 0));
    return el("div", { class: "plan" }, el("strong", {}, name), ...cards, !names.length ? el("p", { class: "hint" }, problem || "Not known yet. It comes with the next reply.") : id === "claude" && el("p", { class: "hint" }, "As of " + (old < 60 ? "just now" : near(old) + " ago") + ". The numbers come with the model's replies."));
  };
  const load = async () => {
    try {
      const { plans, now } = await app.api("GET", "usage");
      rest.replaceChildren(...(plans.length ? plans.map((p) => plan(p, now)) : [el("p", { class: "hint" }, "Claude Code, Grok and Antigravity tell how much of your plan is used. None of them is connected.")]));
    } catch (e) { rest.replaceChildren(el("p", { class: "hint" }, e.message)); }
    if (app.state.links.some((l) => l.id === "chatgpt" && l.connected)) rest.append(el("p", { class: "hint" }, el("a", { class: "link", href: "https://chatgpt.com/settings/usage", target: "_blank", rel: "noreferrer noopener" }, "See your ChatGPT usage"), ". Apps can't read it."));
  };
  rest.append(el("p", { class: "hint" }, "Looking..."));
  load();
  const again = setInterval(() => (rest.isConnected ? load() : rest.closest("dialog")?.open || document.querySelector("dialog.settings") || clearInterval(again)), 30000);
  return rest;
}

function agentModels(change, whenChanged) { // the ones that subagents can use, with the default on top
  const node = el("section", { class: "models" }), called = (id) => (id ? exactName(id) : "Same as the chat");
  const set = (what) => change({ agent_models: what }); // it's drawn again when it has changed
  const draw = () => {
    const list = app.state.settings.agent_models, add = el("select", { "aria-label": "Add a model", onchange: (e) => set({ add: e.target.value === "same" ? "" : e.target.value }) }, el("option", { selected: true, disabled: true, value: "-" }, "Add a model"), ...modelChoices("", list.includes("") ? [] : [["same", called("")]]));
    for (const o of add.querySelectorAll("option")) if (list.includes(o.value)) o.remove();
    node.replaceChildren(el("h3", {}, "Models"), el("p", { class: "hint" }, list.length > 1 ? "The model of a chat can choose one of these for each subagent. When it doesn't, it's the default." : "Every subagent uses this one. Add more, and the model of a chat can choose between them."),
      el("ul", {}, ...list.map((id, n) => el("li", {}, el("span", {}, called(id)), n ? el("button", { class: "link", type: "button", onclick: () => set({ first: id }) }, "Make default") : list.length > 1 && el("span", { class: "hint" }, "Default"),
        list.length > 1 && el("button", { class: "icon", type: "button", "aria-label": "Remove " + called(id), onclick: () => set({ remove: id }) }, icon("x"))))),
      ...(add.options.length > 1 ? [add] : []));
  };
  whenChanged(draw);
  return node;
}

function startSwitch() { // the system knows this one, and it's only asked when you see it
  const node = el("input", { type: "checkbox", role: "switch", disabled: true });
  const use = (work) => attempt(async () => { node.disabled = true; try { node.checked = (await work()).on; } catch (e) { node.checked = was; throw e; } finally { node.disabled = false; was = node.checked; } })();
  let was = false;
  node.addEventListener("change", () => { const on = node.checked; use(() => app.api("POST", "autostart", { on })); });
  new IntersectionObserver((seen, eye) => { if (seen.some((s) => s.isIntersecting)) { eye.disconnect(); use(() => app.api("GET", "autostart")); } }).observe(node);
  return node;
}

export function showSettings(open) { // open: the name of a group
  const { state } = app, closed = new AbortController();
  const on = (kind, draw) => happened.addEventListener(kind, draw, { signal: closed.signal });
  const whenChanged = (draw) => { draw(); on("links", draw); on("settings", draw); }; // the models change while this is open
  // Shows what is saved, also when another window changes it. But what you are typing stays.
  const follow = (node, read, name = "value") => {
    const show = () => { node[name] = read(); shown = String(node[name]); };
    let shown;
    show();
    on("settings", () => { if (name !== "value" || document.activeElement !== node || [shown, String(read())].includes(node.value)) show(); });
    return node;
  };
  let last = Promise.resolve(); // one after the other
  const change = (values) => (last = last.catch(() => {}).then(() => save(values)));
  const save = (values) => attempt(async () => { try { app.took(await app.api("PATCH", "settings", values)); happened.dispatchEvent(new Event("settings")); } catch (e) { const name = now.name; box.close(); showSettings(name); throw e; } })(); // what wasn't accepted doesn't stay on the page
  const row = (title, control, hint) => ({ text: title + " " + (hint || "") + " " + [...(control.options || [])].map((o) => o.text).join(" "), node: el("label", { class: "setting" }, el("span", {}, title, hint && el("span", { class: "hint" }, hint)), control) });
  const onoff = (name, then) => follow(el("input", { type: "checkbox", role: "switch", onchange: async (e) => { await change({ [name]: e.target.checked }); then?.(); } }), () => state.settings[name], "checked");
  const wide = (title, node, hint = "") => ({ text: title + " " + hint, node });
  const pick = (name, options, then) => follow(el("select", { onchange: async (e) => { await change({ [name]: e.target.value }); then?.(); } }, ...options.map(([v, t]) => el("option", { value: v }, t))), () => (options.some(([v]) => v === String(state.settings[name])) ? state.settings[name] : options[0][0])); // a theme can be gone
  const number = (name, min, max) => follow(el("input", { type: "number", min, max, onchange: (e) => (e.target.value && e.target.checkValidity() ? change({ [name]: Number(e.target.value) }) : (e.target.value = state.settings[name])) }), () => state.settings[name]);
  const gigabytes = (name) => { const size = () => Math.round(state.settings[name] / 102.4) / 10; return follow(el("input", { type: "number", min: 1, max: 1000, step: "any", onchange: (e) => (e.target.value && e.target.checkValidity() ? change({ [name]: Math.round(Number(e.target.value) * 1024) }) : (e.target.value = size())) }), size); };
  const machine = state.machine, automatic = (name, most, least = 0.5) => follow(amount(machine.automatic[name], least, most, (n) => change({ [name]: n })), () => state.settings[name] || "");
  const pickModel = (name, extra) => {
    const node = el("select", { onchange: (e) => change({ [name]: e.target.value }) });
    whenChanged(() => node.replaceChildren(...modelChoices(state.settings[name], extra)));
    return node;
  };
  const late = lateness(state.settings.late_seconds, (n) => change({ late_seconds: n }));
  on("settings", () => { if (!late.typing()) late.show(state.settings.late_seconds); });
  const folding = [["closed", "Folded"], ["open", "Shown in full"]];
  const exa = el("input", { class: "field", type: "password", autocomplete: "off", required: true, "aria-label": "Exa key" });
  const setExa = (key, said) => attempt(async () => { app.took(await app.api("PATCH", "settings", { exa_key: key() })); exa.value = ""; happened.dispatchEvent(new Event("settings")); say(said); });
  const removeExa = el("button", { class: "button", type: "button", onclick: setExa(() => "", "Key removed. Search uses the free limit.") }, "Remove");
  whenChanged(() => { exa.placeholder = state.settings.exa_key_set ? "Saved. Type a new one to change it" : "Not needed for everyday use"; removeExa.hidden = !state.settings.exa_key_set; });

  const groups = [
    { name: "Chat defaults", image: "message-square", hint: "Applies to new chats only.", rows: [
      row("Model", pickModel("model")), row("Reasoning effort", pick("effort", levels)),
      row("Graphics card", onoff("gpu"), state.gpu_here ? "Lets programs in the container use it. Each chat has its own switch under Tools." : "WSL doesn't offer one on this PC, so this does nothing yet.")] },
    { name: "Subagents", image: "bot", hint: "Applies to every subagent that starts from now on.", rows: [
      wide("Models for subagents default", agentModels(change, whenChanged)),
      row("Reasoning effort", pick("agent_effort", [["", "Same as the chat"], ...levels]))] },
    { name: "Tools", image: "sliders-horizontal", hint: "Applies to new chats only.", rows: state.tools.map((t) => row(t.label, follow(el("input", { type: "checkbox", role: "switch", onchange: (e) => change({ tools_off: { [t.name]: !e.target.checked } }) }), () => !state.settings.tools_off.includes(t.name), "checked"))) },
    { name: "Conversation", image: "messages-square", rows: [
      wide("Your instructions for every chat", el("label", { class: "setting tall" }, el("span", {}, "Your instructions for every chat", el("span", { class: "hint" }, "Qubane adds only a short text of its own about the container and the folders.")), follow(el("textarea", { class: "field", onchange: (e) => change({ instructions: e.target.value }) }), () => state.settings.instructions))),
      row("Messages while the model works", pick("messages", [["step", "Sent after the current tool call"], ["turn", "Sent after its turn"]])),
      row("Scheduled tasks that were missed", pick("late_tasks", [["run", "Run late"], ["skip", "Skip when too late"]]), "They only run while Qubane does. A missed one runs once when Qubane is back."), row("Too late after", late, "Only counts when missed tasks are skipped. Each task can have its own rule."),
      row("Model for chat titles", pickModel("title_model", [["", "Same as the chat"], ["none", "None, use the first words"]]), "It gets the beginning of your first message."),
      row("Answer questions about web pages separately", onoff("web_answers"), "When the model has a question about a long page, a request of its own reads the page and the model only gets the answer. The model can always get the original text."), row("Model for web pages", pickModel("web_model", [["", "Same as the chat"]]), "It reads up to 200,000 characters for a question. A cheaper model saves money, but gets the page and the question."),
      row("Summarize a chat when it is this full (%)", number("summarize_at_percent", 10, 95)), row("Context size in tokens", number("context_tokens", 20000, 2000000), "The most a chat can hold. Less with models that take in less.")] },
    { name: "Skills", image: "book-open", hint: "Instructions for a kind of task, often with files. Start one with / in a message, or let the model start it when it fits.", rows: [wide("Skills " + state.skills.map((k) => k.name).join(" "), skillsPanel())] },
    { name: "Memory", image: "brain", hint: "Texts that the model keeps between chats. Connect a bucket with the brain at the top of a chat. Several chats can use the same one.", rows: [wide("Memory buckets " + state.buckets.map((b) => b.name).join(" "), memoryPanel())] },
    { name: "MCP servers", image: "plug", hint: "Tools from other programs and online services, such as GitHub or a calendar. Switch them on for a chat under Tools.", rows: [wide("MCP servers connectors " + state.servers.map((x) => x.name).join(" "), serversPanel())] },
    { name: "Appearance", image: "palette", hint: "To make your own theme, copy a file from " + state.themes_at + " to " + state.data + "/themes and change it.", rows: [
      row("Theme", pick("theme", [["auto", "Match the system (light or dark)"], ...state.themes.map((t) => [t.id, t.name + (t.own ? " (yours)" : "")])])),
      row("Reasoning", pick("reasoning", folding, app.refold)), row("Tool calls", pick("tool_calls", folding, app.refold)),
      row("Group steps", onoff("group_steps", app.refold), "Thoughts and tool calls that follow each other are folded under one line.")] },
    ...(state.desktop.system ? [{ name: "Desktop", image: "monitor", rows: [
      state.desktop.starts && row(state.desktop.system === "windows" ? "Start with Windows" : "Start when you log in", startSwitch(), "Scheduled tasks only run while Qubane does."),
      row("Tell me when a chat is done or needs me", onoff("notify"), state.desktop.tells ? "With a notification, and only while you don't have Qubane in view." : "This needs notify-send, which is in the package libnotify-bin (Debian and Ubuntu) or libnotify.")].filter(Boolean) }] : []),
    { name: "Connections", image: "link", hint: "Where the models come from. You choose one for each chat.", rows: [
      wide("Models Claude Code ChatGPT Grok xAI Antigravity Gemini Google Anthropic OpenAI API key sign in out local server Ollama LM Studio vLLM OpenRouter", linksPanel()),
      wide("Web search Exa key", el("section", {}, el("h3", {}, "Web search"), el("form", { onsubmit: setExa(() => exa.value, "Key saved.") },
        el("label", { class: "row" }, el("span", {}, "Exa key"), el("span", { class: "with-button" }, exa, el("button", { class: "button", type: "submit" }, "Save"), removeExa)), el("p", { class: "hint" }, "Search works without a key, with a daily limit."))))] },
    { name: "Usage", image: "chart-pie", rows: [wide("Usage plan limits", usagePanel())] },
    { name: "Limits", image: "circle-gauge", hint: "Storage is for each chat, and only takes space when it's filled. Existing chats get more of it the next time their container starts, and never less.", rows: [
      row("Memory for a chat (GB)", automatic("memory_gb", machine.memory_gb), (machine.windows ? "WSL has " : "This PC has ") + machine.memory_gb + " GB for all containers together." + (machine.windows ? " You can give it more in the app WSL Settings." : "") + " A subagent gets half of what its chat has."),
      row("Processor cores for a chat", automatic("cpus", machine.cpus), "Up to " + machine.cpus + ". You can set both for one chat too, in its information."),
      row("Subagents at the same time", automatic("agents_at_once", 50, 1), "For each chat. More of them wait for their turn. Each has a container of its own, which takes memory."), row("Workspace size (GB)", gigabytes("workspace_mb"), "You can set this for one chat too, in its information."), row("Size for temporary files (GB)", gigabytes("temp_mb")), row("Archive size (GB)", gigabytes("archive_mb")), row("Size for changes to review (GB)", gigabytes("changes_mb")),
      row("Stop unused containers after (minutes)", number("idle_stop_minutes", 0, 10000), "0 means never"), row("Delete unused workspaces after (days)", number("expire_days", 0, 3650), "Counted from the last use. 0 means never. Pinned chats and chats with a scheduled task keep them, and messages and archives always stay.")] }];

  let now = groups.find((g) => g.name === open) || groups[0];
  const page = el("div", { class: "settings-page", tabindex: "-1" }), find = el("input", { class: "field", type: "search", placeholder: "Search settings", "aria-label": "Search settings" });
  const tabs = groups.map((g) => el("button", { class: "nav", type: "button", onclick: () => { now = g; find.value = ""; show(); } }, icon(g.image), g.name));
  const show = () => {
    const words = find.value.toLowerCase().split(/\s+/).filter(Boolean), found = [];
    groups.forEach((g, i) => {
      const rows = g.rows.filter((r) => words.length ? words.every((w) => (g.name + " " + r.text).toLowerCase().includes(w)) : g === now);
      tabs[i].classList.toggle("on", !words.length && g === now);
      if (!words.length && g === now) tabs[i].setAttribute("aria-current", "true"); else tabs[i].removeAttribute("aria-current");
      if (rows.length) found.push(el("section", {}, el("h3", {}, g.name), g.hint && el("p", { class: "hint" }, g.hint), ...rows.map((r) => r.node)));
    });
    page.replaceChildren(...(found.length ? found : [el("p", { class: "hint" }, "No matching settings")]));
    page.scrollTop = 0;
  };
  find.addEventListener("input", show);
  const box = dialog({ title: "Settings", cls: "settings" }, el("div", { class: "columns" }, el("div", { class: "tabs-side" }, find, ...tabs, el("p", { class: "hint version" }, "Qubane " + state.version)), page));
  box.addEventListener("close", () => closed.abort());
  tabs[groups.indexOf(now)].focus();
  show();
}
