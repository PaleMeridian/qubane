// The live view of the browser Claude uses, and taking control of it.
import { named } from "/links.js";
import { el } from "/md.js";
import { icon } from "/icons.js";
import { act as tool, whileSeen } from "/ui.js";
import { app, closePanel, openPanel, panelOpen } from "/panel.js";

const put = new Set(); // chats where you closed the view: it doesn't open by itself again

export async function openBrowser(byItself = false) {
  const cid = app.chat.id;
  if (byItself && put.has(cid)) return;
  put.delete(cid);
  const send = (what, body) => app.api("POST", "chats/" + cid + "/browser/" + what, body || {});
  let state = null, over = null, held = 0, queue = [], sending = false, dead = false, mine = false, size = [1280, 800];

  const canvas = el("canvas", { width: 1280, height: 800, "aria-label": "What the browser shows" });
  const keys = el("textarea", { class: "keys", "aria-label": "The browser. What you type goes to the page. Press Shift+Escape to leave it.", autocomplete: "off", spellcheck: "false", hidden: true });
  const note = el("p", { class: "status", role: "status" });
  const sized = el("p", { class: "status", hidden: true });
  const bars = el("div", { class: "bars" }), stage = el("div", { class: "stage" }, canvas, keys, bars, note), files = el("div", {});
  const url = el("input", { class: "field", "aria-label": "Address", spellcheck: "false", autocomplete: "off" });
  const steps = [["arrow-left", "Back", { t: "back" }], ["arrow-right", "Forward", { t: "forward" }], ["rotate-cw", "Reload", { t: "reload" }]].map(([name, label, event]) => tool(name, label, () => push(event)));
  const tabs = el("div", { class: "tabs" }), who = el("div", { class: "who" }), warning = el("p", { class: "status careful", role: "status" });
  const bar = el("form", { class: "address", onsubmit: (e) => { e.preventDefault(); if (url.value.trim()) { push({ t: "open", url: url.value }); url.blur(); keys.focus(); } } }, ...steps, url);
  const body = el("div", { class: "browser" }, who, tabs, bar, stage, warning, sized, files);

  // ---- the page in the browser gets the size of this panel, so it fills it
  let told = "", soon = null;
  function fit() { // the picture that's there now, as large as it can be
    const k = Math.min(stage.clientWidth / size[0], stage.clientHeight / size[1]);
    if (k > 0) { canvas.style.width = size[0] * k + "px"; canvas.style.height = size[1] * k + "px"; }
  }
  function tell(fill = false) {
    const width = stage.clientWidth, height = stage.clientHeight;
    if (dead || width < 50 || height < 50 || (told === width + "x" + height && !fill)) return;
    told = width + "x" + height;
    send("size", { width, height, fill }).catch(() => { told = ""; });
  }
  const sizes = new ResizeObserver(() => { fit(); clearTimeout(soon); soon = setTimeout(() => { if (state) tell(); }, 150); });
  sizes.observe(stage);

  // ---- what you do goes to the browser in order, a few events at a time
  function push(event) {
    if (!state?.human) return;
    const last = queue[queue.length - 1];
    if (event.t === "move" && last?.t === "move") queue[queue.length - 1] = event;
    else if (event.t === "wheel" && last?.t === "wheel") Object.assign(last, { dx: last.dx + event.dx, dy: last.dy + event.dy });
    else queue.push(event);
    if (!sending) pump();
  }
  async function pump() {
    sending = true;
    while (queue.length) {
      const events = queue.splice(0, 200);
      try {
        const answer = await send("do", { events });
        note.textContent = "";
        if (answer.choose) choose(answer.choose);
        if (answer.copied) navigator.clipboard.writeText(answer.copied).then(() => { note.textContent = "Copied."; setTimeout(() => { if (note.textContent === "Copied.") note.textContent = ""; }, 1500); }, () => { note.textContent = "Your browser didn't allow copying."; });
      } catch (e) { note.textContent = e.message; queue = []; }
    }
    sending = false;
  }

  // ---- mouse and keys
  const mods = (e) => (e.altKey ? 1 : 0) + (e.ctrlKey ? 2 : 0) + (e.metaKey ? 4 : 0) + (e.shiftKey ? 8 : 0);
  const within = (v, most) => Math.min(most - 1, Math.max(0, Math.round(v * most)));
  const at = (e) => { const r = canvas.getBoundingClientRect(); return { x: within((e.clientX - r.left) / r.width, size[0]), y: within((e.clientY - r.top) / r.height, size[1]), m: mods(e) }; };
  const button = (e) => ["left", "middle", "right"][e.button] || "left";
  let clicks = 0, last = { time: 0 };
  keys.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    keys.focus();
    over?.remove(); over = null;
    keys.setPointerCapture(e.pointerId);
    clicks = e.timeStamp - last.time < 450 && Math.abs(e.clientX - last.x) < 5 && Math.abs(e.clientY - last.y) < 5 && last.b === e.button ? clicks + 1 : 1;
    last = { time: e.timeStamp, x: e.clientX, y: e.clientY, b: e.button };
    held = e.buttons;
    push({ t: "down", ...at(e), b: button(e), n: clicks, held });
  });
  keys.addEventListener("pointermove", (e) => push({ t: "move", ...at(e), held: e.buttons }));
  keys.addEventListener("pointerup", (e) => { held = e.buttons; push({ t: "up", ...at(e), b: button(e), n: clicks, held }); });
  keys.addEventListener("contextmenu", (e) => e.preventDefault());
  keys.addEventListener("auxclick", (e) => e.preventDefault());
  keys.addEventListener("wheel", (e) => { if (e.ctrlKey) return; e.preventDefault(); const k = e.deltaMode === 1 ? 32 : 1; push({ t: "wheel", ...at(e), dx: e.deltaX * k, dy: e.deltaY * k }); }, { passive: false });
  const down = new Set();
  let dead_key = false;
  keys.addEventListener("keydown", (e) => {
    e.stopPropagation();
    if (e.key === "Escape" && e.shiftKey) { keys.blur(); who.querySelector("button")?.focus(); return; }
    const typed = [...e.key].length === 1, alt = e.getModifierState("AltGraph"), plain = alt || !(e.ctrlKey || e.metaKey || e.altKey), letter = e.key.toLowerCase();
    if (e.isComposing || e.key === "Dead" || e.key === "Process") { dead_key = true; return; } // accents: the finished letter comes as text
    if (dead_key && typed) return;
    if (!plain && letter === "v") return; // the text comes with "paste"
    if (!plain && (letter === "c" || letter === "x")) { e.preventDefault(); return push({ t: "copy", cut: letter === "x" }); }
    e.preventDefault();
    if (e.key === "F5" || (!plain && letter === "r")) return push({ t: "reload" });
    down.add(e.code);
    push({ t: "key", key: e.key, code: e.code, v: e.keyCode, m: alt ? 0 : mods(e), again: e.repeat, text: typed && plain ? e.key : e.key === "Enter" ? "\r" : e.key === "Tab" ? "\t" : "" });
  });
  keys.addEventListener("keyup", (e) => { e.stopPropagation(); if (!down.delete(e.code)) return; e.preventDefault(); push({ t: "key", up: true, key: e.key, code: e.code, v: e.keyCode, m: mods(e) }); });
  const typed = () => { if (keys.value) push({ t: "text", text: keys.value }); keys.value = ""; dead_key = false; };
  keys.addEventListener("input", (e) => { if (!e.isComposing) typed(); });
  keys.addEventListener("compositionend", typed);
  keys.addEventListener("paste", (e) => { e.preventDefault(); const text = e.clipboardData.getData("text/plain"); if (text) push({ t: "text", text }); });
  keys.addEventListener("blur", () => { down.clear(); push({ t: "free" }); });

  function choose({ x, y, choices }) { // a drop-down's own list isn't part of the picture
    over?.remove();
    const pick = (n) => { over?.remove(); over = null; if (n !== null) push({ t: "choose", x, y, n }); keys.focus(); };
    over = el("div", { class: "choices-list", role: "listbox", onkeydown: (e) => { e.stopPropagation(); const all = [...over.querySelectorAll("button:enabled")], i = all.indexOf(document.activeElement); if (e.key === "Escape") pick(null); else if (e.key === "ArrowDown") { e.preventDefault(); all[i + 1]?.focus(); } else if (e.key === "ArrowUp") { e.preventDefault(); all[i - 1]?.focus(); } } },
      ...choices.map((c) => el("button", { type: "button", role: "option", "aria-selected": String(c.on), disabled: c.off, onclick: () => pick(c.n) }, c.text.trim() || "(empty)")));
    const k = canvas.offsetWidth / size[0], left = canvas.offsetLeft + x * k, top = canvas.offsetTop + y * k, below = y <= size[1] / 2;
    over.style.left = Math.min(stage.clientWidth * .7, left) + "px";
    over.style[below ? "top" : "bottom"] = (below ? top : stage.clientHeight - top) + "px";
    stage.append(over);
    (over.querySelector("[aria-selected=true]") || over.querySelector("button"))?.focus();
  }

  // ---- everything around the picture
  function show(s) {
    const before = state;
    state = s;
    size = [s.width, s.height];
    fit();
    if (!before) tell();
    sized.hidden = !s.fixed;
    if (s.fixed) sized.replaceChildren(named("Claude set the size to ") + s.width + " x " + s.height + ". ", el("button", { class: "link", type: "button", onclick: () => tell(true) }, "Fill the panel"));
    who.className = "who" + (s.human ? " yours" : "");
    if (!before || before.human !== s.human || before.blocked !== s.blocked) who.replaceChildren(
      el("span", {}, s.human ? (s.blocked ? named("You have control. Claude waits for it.") : "You have control.") : named("Claude has control.")),
      el("button", { class: "button" + (s.human ? " main" : ""), type: "button", onclick: app.attempt(() => { mine = !s.human; return send(s.human ? "release" : "take"); }) }, s.human ? named("Give it back to Claude") : "Take control"));
    keys.hidden = !s.human;
    if (s.human && !before?.human && mine) keys.focus(); // not in another window that only watches
    if (!s.human && before?.human && document.activeElement === document.body) who.querySelector("button")?.focus();
    if (!s.human) { over?.remove(); over = null; queue = []; }
    for (const b of steps) b.disabled = !s.human;
    url.readOnly = !s.human;
    if (document.activeElement !== url) url.value = s.url;
    bar.classList.toggle("loading", s.loading);
    tabs.replaceChildren(...s.tabs.map((t) => el("span", { class: t.on ? "tab on" : "tab" }, el("button", { type: "button", title: t.title, disabled: !s.human, onclick: () => push({ t: "tab", id: t.id }) }, t.title === "about:blank" ? "Empty page" : t.title), s.human && el("button", { type: "button", "aria-label": "Close " + t.title, onclick: () => push({ t: "close", id: t.id }) }, icon("x")))),
      s.human && tool("plus", "New tab", () => push({ t: "new" })));
    tabs.querySelector(".on")?.scrollIntoView({ block: "nearest", inline: "nearest" });
    tabs.hidden = s.tabs.length < 2 && !s.human;
    if (JSON.stringify([before?.dialog, before?.chooser, before?.human, before?.downloads, before?.scripted]) !== JSON.stringify([s.dialog, s.chooser, s.human, s.downloads, s.scripted])) extras(s);
  }
  function extras(s) {
    const out = [];
    warning.replaceChildren(...(s.scripted && s.human ? [named("Claude ran a script in this page, and it may still be running. Before you type a password, "), el("button", { class: "link", type: "button", onclick: () => push({ t: "reload" }) }, "load the page again"), "."] : []));
    if (s.dialog) {
      const text = s.dialog.kind === "prompt" && el("input", { class: "field", value: s.dialog.value, "aria-label": "Answer", readonly: !s.human && "" });
      out.push(el("div", { class: "bar" }, el("p", {}, (s.dialog.kind === "alert" ? "The page says: " : "The page asks: ") + s.dialog.text), text, s.human && el("div", { class: "buttons" }, el("button", { class: "button main", type: "button", onclick: () => push({ t: "dialog", ok: true, text: text ? text.value : "" }) }, "OK"), s.dialog.kind !== "alert" && el("button", { class: "button", type: "button", onclick: () => push({ t: "dialog", ok: false }) }, "Cancel"))));
    }
    if (s.chooser && s.human) out.push(el("div", { class: "bar" }, el("p", {}, "The page asks for a file from you."), el("input", { type: "file", multiple: s.chooser.many, "aria-label": "File", onchange: app.attempt(async (e) => {
      const files = await Promise.all([...e.target.files].map((f) => new Promise((done, fail) => { const r = new FileReader(); r.onload = () => done({ name: f.name, data: r.result.split(",")[1] || "" }); r.onerror = fail; r.readAsDataURL(f); })));
      if (files.length) await send("files", { files });
    }) }), el("button", { class: "button", type: "button", onclick: () => push({ t: "no-files" }) }, "Cancel")));
    bars.replaceChildren(...out);
    files.replaceChildren(...s.downloads.map((d) => el("p", { class: "status" }, d.state === "done" ? d.name + " was downloaded to the workspace." : d.state === "failed" ? "The download of " + d.name + " failed: " + d.why + "." : "Downloading " + d.name + "...")));
  }

  // ---- the stream
  const stop = new AbortController(), paper = canvas.getContext("2d");
  async function live(signal) {
    const r = await fetch("/api/chats/" + cid + "/browser/live", { headers: { "X-Qubane-Key": app.key() }, signal });
    if (!r.ok) throw new Error((await r.json()).error);
    const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
    let rest = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) return;
      const lines = (rest + value).split("\n");
      rest = lines.pop();
      for (const line of lines) {
        const m = JSON.parse(line);
        if (m.type === "state") { if (m.state.closed) return; show(m.state); }
        else if (m.type === "frame") {
          const picture = await createImageBitmap(new Blob([Uint8Array.from(atob(m.data), (c) => c.charCodeAt(0))], { type: "image/jpeg" }));
          if (canvas.width !== picture.width || canvas.height !== picture.height) { canvas.width = picture.width; canvas.height = picture.height; }
          paper.drawImage(picture, 0, 0);
          picture.close();
        }
      }
    }
  }
  const frame = (inside, plain, actions = []) => openPanel({ key: "browser", title: "Browser", image: "globe", sub: "Camoucat, in a container of its own", body: inside, plain, actions, onclose: (byHand) => { dead = true; stop.abort(); sizes.disconnect(); if (byHand) put.add(cid); } });
  const again = (text) => {
    if (dead) return;
    dead = true;
    if (panelOpen("browser")) openPanel({ key: "browser", title: "Browser", image: "globe", fill: true, body: el("div", {}, el("p", { class: "hint" }, text), el("button", { class: "button", type: "button", onclick: app.attempt(() => openBrowser()) }, "Start it")), onclose: (byHand) => { if (byHand) put.add(cid); } });
  };
  frame(body, true, [el("button", { class: "bare", type: "button", title: "Close the browser itself. Its logins and tabs are gone then.", onclick: app.attempt(async () => { await send("close"); closePanel("browser"); }) }, "Quit")]);
  note.textContent = "Starting...";
  try {
    if (!byItself) await send("start");
    note.textContent = "";
    await whileSeen(stage, stop.signal, live);
    again("The browser isn't running.");
  } catch (e) { if (e.name !== "AbortError") again(e.message); }
}
