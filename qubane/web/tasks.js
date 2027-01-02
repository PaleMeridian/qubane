// Scheduled tasks: what is planned, what has ended, and the form for one.
import { el } from "/md.js";
import { icon } from "/icons.js";
import { act, app, attempt, confirmed, dialog, line, pop, say } from "/ui.js";
import { happened } from "/library.js";

const day = (at) => new Date(at * 1000), pad = (n) => String(n).padStart(2, "0");
export const moment = (at) => { // "today at 9:00", "Mon 28 Dec at 9:00"
  const d = day(at), now = new Date(), time = d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
  const away = Math.round((new Date(d).setHours(0, 0, 0, 0) - new Date(now).setHours(0, 0, 0, 0)) / 864e5);
  return (away === 0 ? "today" : away === 1 ? "tomorrow" : away === -1 ? "yesterday" : d.toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short", ...(d.getFullYear() !== now.getFullYear() && { year: "numeric" }) })) + " at " + time;
};
const DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
const often = (minutes) => { const [n, unit] = minutes % 1440 === 0 ? [minutes / 1440, "day"] : minutes % 60 === 0 ? [minutes / 60, "hour"] : [minutes, "minute"]; return "Every " + (n === 1 ? unit : n + " " + unit + "s"); };
const simple = (cron) => { const m = cron?.match(/^(\d{1,2}) (\d{1,2}) \* \* (\*|1-5|[0-6])$/); return m && { time: pad(m[2]) + ":" + pad(m[1]), days: m[3] }; };
const clockOf = (time) => new Date("2000-01-01T" + time).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
const rhythm = (t) => { const s = simple(t.cron); return t.every ? often(t.every) : s ? (s.days === "*" ? "Every day" : s.days === "1-5" ? "On weekdays" : "Every " + DAYS[s.days]) + " at " + clockOf(s.time) : t.cron ? "On the schedule " + t.cron : "Once"; };
const ended = (t) => ["done", "missed"].includes(t.state);
const change = (t, values) => app.api("PATCH", "tasks/" + t.id, values);

export function showTasks() {
  let page = "active";
  const inside = el("div", { class: "inside" });
  const draw = () => {
    if (inside.dataset.shown && !inside.isConnected) return happened.removeEventListener("tasks", draw);
    const all = app.state.tasks, active = all.filter((t) => !ended(t)).sort((a, b) => (a.state === "paused") - (b.state === "paused") || a.next - b.next), old = all.filter(ended).sort((a, b) => b.ended - a.ended);
    const tab = (key, name, n) => el("button", { class: "tab-button", type: "button", role: "tab", "aria-selected": String(page === key), onclick: () => { page = key; draw(); } }, name, n > 0 && el("span", {}, n));
    const focused = inside.contains(document.activeElement) && document.activeElement.getAttribute("role") === "tab";
    inside.replaceChildren(el("div", { class: "task-bar" }, el("div", { role: "tablist" }, tab("active", "Active", active.length), tab("ended", "Ended", old.length)), el("span", { class: "space" }),
      page === "ended" && old.length > 0 && el("button", { class: "bare", type: "button", onclick: attempt(async () => { if (await confirmed("Clear the ended tasks?", "They're removed from this list. The chats they ran in stay.", "Clear")) await app.api("DELETE", "tasks"); }) }, "Clear"),
      page === "active" && el("button", { class: "button", type: "button", onclick: () => taskDialog() }, "New task")),
      ...(page === "active" ? active : old).map((t) => row(t, box)),
      ...((page === "active" ? active : old).length ? [] : [el("p", { class: "hint" }, page === "active" ? "Nothing is planned. Make a task here, or ask the model to do something later or regularly." : "No ended tasks.")]));
    if (focused) inside.querySelector("[aria-selected=true]").focus();
  };
  const box = dialog({ title: "Scheduled tasks", cls: "tasks" }, inside);
  inside.dataset.shown = "1";
  happened.addEventListener("tasks", draw);
  draw();
}

function row(t, box) {
  const over = ended(t), open = (id) => { box.close(); app.openChat(id); };
  const when = over ? (t.state === "missed" ? t.note || "Missed" : "Ran " + moment(t.last)) : rhythm(t) + (t.state === "paused" ? ". Paused" : t.waits ? ". Waits until the chat is free" : (t.at ? ", " : ". Next ") + moment(t.next));
  return el("div", { class: "entry" }, el("button", { class: "about", type: "button", title: t.prompt, onclick: () => taskDialog(t) }, el("strong", {}, t.name, t.frozen && !over && icon("snowflake"), t.state === "paused" && icon("pause")), el("span", { class: "hint" }, when), !over && t.note && el("span", { class: "hint" }, "Last time: " + t.note)),
    el("button", { class: "link of-chat", type: "button", title: t.fresh ? "It runs in a new chat each time" : "It runs in this chat", onclick: () => open(t.chat) }, t.title),
    act("ellipsis", "Options for " + t.name, (e) => pop(e.currentTarget, { title: t.name, end: true },
      over ? line("calendar-clock", "Schedule again", () => taskDialog(t)) : line("pencil", "Edit", () => taskDialog(t)),
      !over && line("play", "Run now", attempt(async () => { await app.api("POST", "tasks/" + t.id + "/run"); say("Started."); })),
      !over && line(t.state === "paused" ? "play" : "pause", t.state === "paused" ? "Resume" : "Pause", attempt(() => change(t, { paused: t.state !== "paused" }))),
      !over && line("snowflake", t.frozen ? "Let the model change it" : "Freeze, so the model can't change it", attempt(() => change(t, { frozen: !t.frozen }))),
      t.last_chat && t.last_chat !== t.chat && line("message-square", "Open its last run", () => open(t.last_chat)),
      line("trash", "Delete", attempt(async () => { if (over || await confirmed("Delete this task?", "“" + t.name + "” won't run any more.", "Delete", { danger: true })) await app.api("DELETE", "tasks/" + t.id); }), { class: "warn" })), { "data-tip": "Options" }));
}

const UNITS = [[1, "seconds"], [60, "minutes"], [3600, "hours"]];
const told = (s) => { const [n, unit] = UNITS.findLast(([n]) => s % n === 0 && (s || n === 1)); return s / n + " " + (s === n ? unit.slice(0, -1) : unit); };
export function lateness(seconds, save) { // a number and its unit. save(seconds) when it changes. What can't be saved doesn't stay
  const n = el("input", { type: "number", min: 0, max: 100000, "aria-label": "How late", required: true }), u = el("select", { "aria-label": "Unit" }, ...UNITS.map(([v, t]) => el("option", { value: v }, t)));
  const read = () => Math.round(Number(n.value) * Number(u.value));
  const show = (s) => { u.value = s && s % 3600 === 0 ? 3600 : s && s % 60 === 0 ? 60 : 1; n.value = s / u.value; };
  show(seconds);
  const tell = () => { if (n.checkValidity()) save?.(seconds = read()); else if (save) show(seconds); };
  n.addEventListener("change", tell); u.addEventListener("change", tell);
  return Object.assign(el("span", { class: "lateness" }, n, u), { seconds: read, typing: () => document.activeElement === n && read() !== seconds, show: (s) => { if (s !== seconds) show(seconds = s); } });
}

export function taskDialog(t) { // without a task: a new one
  const s = simple(t?.cron), start = new Date(Date.now() + 36e5), local = (d) => d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + "T" + pad(d.getHours()) + ":" + pad(d.getMinutes());
  const chats = [...app.state.chats.values()].filter((c) => !c.parent && (!c.unused || c.id === app.state.current)).sort((a, b) => b.talked - a.talked);
  const name = el("input", { class: "field", value: t?.name || "", required: true, maxlength: "80", placeholder: "Morning report" }), prompt = el("textarea", { class: "field", required: true, maxlength: "20000", value: t?.prompt || "", placeholder: "Say everything the model has to do then." });
  const kinds = [["once", "Once"], ["every", "Again and again, with time in between"], ["days", "On certain days"], ["cron", "Cron schedule"]];
  const first = t?.every ? "every" : t?.cron ? (s ? "days" : "cron") : "once";
  const kind = el("select", { class: "field" }, ...kinds.map(([v, n]) => el("option", { value: v, selected: v === first }, n)));
  const at = el("input", { class: "field", type: "datetime-local", required: true, value: local(t?.at && !ended(t) ? day(t.at) : start) });
  const unit = t?.every && t.every % 1440 === 0 ? 1440 : t?.every && t.every % 60 ? 1 : 60;
  const every = el("input", { class: "field", type: "number", min: 1, required: true, value: t?.every ? t.every / unit : 1, "aria-label": "How many" }), units = el("select", { class: "field", "aria-label": "Unit" }, ...[[1, "minutes"], [60, "hours"], [1440, "days"]].map(([v, n]) => el("option", { value: v, selected: v === unit }, n)));
  const days = el("select", { class: "field", "aria-label": "Days" }, ...[["*", "Every day"], ["1-5", "Weekdays"], ...[1, 2, 3, 4, 5, 6, 0].map((d) => [String(d), "Every " + DAYS[d]])].map(([v, n]) => el("option", { value: v, selected: v === s?.days }, n))), time = el("input", { class: "field", type: "time", required: true, value: s?.time || "09:00", "aria-label": "Time" });
  const cron = el("input", { class: "field", required: true, value: t?.cron || "0 9 * * 1-5", spellcheck: "false", "aria-label": "Cron schedule" });
  const parts = { once: [at], every: [every, units], days: [days, time], cron: [cron] }, slot = el("div", { class: "with-button" });
  const fill = () => slot.replaceChildren(...parts[kind.value]);
  kind.addEventListener("change", fill);
  fill();
  const upTo = () => { every.max = Math.floor(527040 / units.value); }; // a year
  units.addEventListener("change", upTo);
  upTo();
  const timing = () => ({ once: { at: at.value }, every: { every: Math.round(Number(every.value) * Number(units.value)) }, days: { cron: Number(time.value.slice(3)) + " " + Number(time.value.slice(0, 2)) + " * * " + days.value }, cron: { cron: cron.value } }[kind.value]);
  const before = JSON.stringify([kind.value, timing()]);
  const chat = t ? el("p", {}, t.title) : el("select", { class: "field" }, ...chats.map((c) => el("option", { value: c.id, selected: c.id === app.state.current }, c.title)));
  const fresh = el("select", { class: "field" }, ...[["", "In that chat, which goes on"], ["new", "In a new chat each time"]].map(([v, n]) => el("option", { value: v, selected: !!v === !!t?.fresh }, n)));
  const { late_tasks, late_seconds } = app.state.settings;
  const late = el("select", { class: "field" }, ...[["", "Same as in Settings (now: " + (late_tasks === "run" ? "run late" : "skip if more than " + told(late_seconds) + " late") + ")"], ["-1", "Always run late"], ["-2", "Skip if too late, using the time from Settings"], ["skip", "Skip if later than…"]].map(([v, n]) => el("option", { value: v, selected: v === (t?.late === null || !t ? "" : t.late < 0 ? String(t.late) : "skip") }, n)));
  const most = lateness(t && t.late !== null && t.late >= 0 ? t.late : late_seconds), showMost = () => { most.hidden = late.value !== "skip"; for (const part of most.children) part.disabled = most.hidden; }; // or an empty one that nobody sees would hold up the form
  late.addEventListener("change", showMost);
  showMost();
  const allow = el("input", { type: "checkbox", role: "switch", checked: t ? !t.frozen : false });
  const box = dialog({ title: !t ? "New task" : ended(t) ? "Schedule again" : "Scheduled task", cls: "small" }, el("form", { class: "inside", onsubmit: attempt(async () => {
    const values = { name: name.value, prompt: prompt.value, new_chat: !!fresh.value, frozen: !allow.checked, late: late.value === "" ? null : late.value === "skip" ? most.seconds() : Number(late.value) };
    if (!t || ended(t) || JSON.stringify([kind.value, timing()]) !== before) Object.assign(values, timing());
    if (t) await change(t, values); else await app.api("POST", "tasks", { chat: chat.value, ...values });
    box.close();
  }) },
    el("label", { class: "row" }, el("span", {}, "Name"), name), el("label", { class: "row" }, el("span", {}, "Message to the model"), prompt),
    el("label", { class: "row" }, el("span", {}, "When"), kind), el("div", { class: "row-under" }, slot),
    el("label", { class: "row" }, el("span", {}, "Chat it belongs to"), chat),
    el("label", { class: "row" }, el("span", {}, "Where it runs"), fresh, el("small", {}, "A new chat gets the same model, tools and shared folders, but not the files and memory.")),
    el("label", { class: "row" }, el("span", {}, "When Qubane wasn't running at that time"), late), el("div", { class: "row-under" }, most),
    el("label", { class: "switch" }, el("span", {}, "The model can change and delete it"), allow),
    el("button", { class: "button wide main", type: "submit" }, !t ? "Schedule" : ended(t) ? "Schedule again" : "Save")));
  if (!t) name.focus();
}
