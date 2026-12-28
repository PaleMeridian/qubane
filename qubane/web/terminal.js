// A terminal in the chat's container, in the panel next to the chat.
import { el } from "/md.js";
import { app, attempt, whileSeen } from "/ui.js";
import { closePanel, openPanel, panelOpen } from "/panel.js";

let library = null;
function load() { // xterm.js puts its colors in style elements, which this page doesn't allow. A sheet made by a script is the same thing.
  return library ??= (async () => {
    const make = Document.prototype.createElement;
    document.createElement = function (tag, options) {
      if (String(tag).toLowerCase() !== "style") return make.call(document, tag, options);
      const node = make.call(document, "span"), sheet = new CSSStyleSheet();
      node.hidden = true;
      document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
      Object.defineProperty(node, "textContent", { set: (text) => sheet.replaceSync(text), get: () => "" });
      node.remove = () => { document.adoptedStyleSheets = document.adoptedStyleSheets.filter((s) => s !== sheet); Element.prototype.remove.call(node); };
      return node;
    };
    const css = el("link", { rel: "stylesheet", href: "/vendor/xterm/xterm.css" });
    const ready = new Promise((done) => { css.onload = css.onerror = done; });
    document.head.prepend(css);
    const [{ Terminal }, { FitAddon }] = await Promise.all([import("/vendor/xterm/xterm.mjs"), import("/vendor/xterm/addon-fit.mjs"), ready]);
    return { Terminal, FitAddon };
  })();
}

export async function openTerminal() {
  const id = app.chat.id, path = "chats/" + id + "/terminal", stop = new AbortController();
  const screen = el("div", { class: "terminal" }), note = el("p", { class: "hint status", role: "status" }, "Starting...");
  const end = el("button", { class: "bare", type: "button", title: "Close the shell and what still runs in it", onclick: attempt(async () => { await app.api("DELETE", path); closePanel("terminal"); }) }, "End");
  let term = null, watch = null;
  openPanel({ key: "terminal", title: "Terminal", image: "square-terminal", sub: "bash in this chat's container", plain: true, actions: [end], body: el("div", { class: "terminal-box" }, screen, note), onclose: () => { stop.abort(); watch?.disconnect(); term?.dispose(); } });
  const { Terminal, FitAddon } = await load();
  if (stop.signal.aborted) return;
  const css = getComputedStyle(document.documentElement), color = (name) => css.getPropertyValue(name).trim();
  term = new Terminal({ fontFamily: color("--mono"), fontSize: 13, lineHeight: 1.25, cursorBlink: true, scrollback: 5000,
    theme: { background: "#17191e", foreground: "#dfe9ef", cursor: "#dfe9ef", selectionBackground: "#4a7ab380" },
    linkHandler: { activate: (e, address) => { if (/^https?:/.test(address)) open(address, "_blank", "noopener,noreferrer"); } } });
  const fit = new FitAddon();
  term.loadAddon(fit);
  term.open(screen);
  fit.fit();
  // Ctrl+C copies when something is selected, and Ctrl+V pastes, as in Windows Terminal.
  term.attachCustomKeyEventHandler((e) => {
    if (e.type !== "keydown" || !e.ctrlKey || e.altKey) return true;
    if (e.code === "KeyV") return false; // the browser pastes
    if (e.code === "KeyC" && (term.hasSelection() || e.shiftKey)) { navigator.clipboard.writeText(term.getSelection()).catch(() => {}); term.clearSelection(); e.preventDefault(); return false; }
    return true;
  });

  let waiting = "", sending = false, live = false, sized = null, known = false, again = false;
  async function send() { // in order, and what is typed meanwhile goes together
    if (sending || !live) return;
    sending = true;
    while (waiting && live) {
      const input = waiting.slice(0, 60000);
      waiting = waiting.slice(input.length);
      try { await app.api("POST", path, { input }); if (live) note.textContent = ""; } catch (e) { note.textContent = e.message; waiting = ""; }
    }
    sending = false;
  }
  // What it already showed is shown again after a switch, with questions of programs to the terminal in it. Their answers were given before.
  term.onData((text) => { if (again && /^\x1b([\]P]|\[[?>]?[\d;]*(c|R|n|\$y))/.test(text)) return; waiting += text; send(); });
  term.onResize(({ cols, rows }) => { clearTimeout(sized); sized = setTimeout(() => { if (live) app.api("POST", path, { size: [cols, rows] }).catch(() => {}); }, 120); });
  watch = new ResizeObserver(() => { if (screen.offsetWidth > 40 && screen.offsetHeight > 40) fit.fit(); });
  watch.observe(screen);
  term.focus();

  const over = (text) => {
    live = false;
    note.replaceChildren(text + " ", el("button", { class: "link", type: "button", onclick: attempt(() => openTerminal()) }, "Start again"));
  };
  const follow = async (signal) => {
    const r = await fetch("/api/" + path + "/" + term.cols + "x" + term.rows + (known ? "/again" : ""), { headers: { "X-Qubane-Key": app.key() }, signal });
    if (!r.ok) throw new Error((await r.json()).error);
    term.reset(); // it sends again what the terminal showed so far
    live = again = known = true;
    note.textContent = "";
    send();
    app.filesChanged?.();
    const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
    let rest = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      const lines = (rest + value).split("\n");
      rest = lines.pop();
      for (const one of lines) {
        const m = JSON.parse(one);
        if (m.output) await new Promise((shown) => term.write(Uint8Array.from(atob(m.output), (c) => c.charCodeAt(0)), shown)); // so a flood waits for the screen
        again = false;
        if (m.over) return over("The shell has ended.");
      }
    }
    over("The connection was lost.");
  };
  const still = setInterval(() => { if (!live && note.isConnected) app.api("POST", path, {}).catch(() => {}); }, 240000); // it isn't seen now, but it's still wanted
  try {
    await whileSeen(screen, stop.signal, (signal) => follow(signal).finally(() => { live = false; }));
  } catch (e) {
    if (stop.signal.aborted || !panelOpen("terminal")) return;
    over(e.message);
  } finally { clearInterval(still); }
}
