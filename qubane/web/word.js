// The page's side of a Word document: the drawing and the typing happen in a sandboxed frame (vendor/word).
import { el } from "/md.js";
import { app } from "/ui.js";
import { Zip } from "/zip.js";
import { picks } from "/doc.js";

export async function wordView({ changed }) {
  const frame = el("iframe", { src: app.state.word, sandbox: "allow-scripts", title: "Word document" }), jobs = new Map();
  let count = 0, dirty = false, begun;
  const ready = new Promise((done) => { begun = done; });
  const hear = (e) => {
    if (e.source !== frame.contentWindow) return;
    const d = e.data;
    if (d.ready) begun();
    else if (d.event === "changed") { dirty = true; changed(); }
    else if (d.event === "focus") dispatchEvent(new Event("focus")); // the window has it again, but only the frame hears of that
    else if (d.event === "open") { if (/^https?:\/\//i.test(d.href)) open(d.href, "_blank", "noopener,noreferrer"); }
    else { const job = jobs.get(d.id); jobs.delete(d.id); d.error ? job?.fail(new Error(d.error)) : job?.done(d.result); }
  };
  addEventListener("message", hear);
  const ask = async (name, given = {}) => {
    await ready;
    return new Promise((done, fail) => { const id = ++count; jobs.set(id, { done, fail }); setTimeout(() => { if (jobs.delete(id)) fail(new Error("The Word document took too long.")); }, 60000); frame.contentWindow.postMessage({ id, name, dark: getComputedStyle(document.documentElement).colorScheme.includes("dark"), ...given }, "*"); });
  };
  const load = async (bytes, again) => { new Zip(bytes); await ask("open", { data: bytes.slice().buffer, again }); dirty = false; }; // Zip says so when it's too large or has a password
  return {
    node: el("div", { class: "page" }, frame), load, dirty: () => dirty,
    setEdit: (on) => { ask("edit", { on }).catch(() => {}); if (on) frame.focus(); },
    async collect() {
      dirty = false;
      const r = await ask("collect");
      return r && { data: new Uint8Array(r.data), done: () => ask("saved", { base: r.base }), failed: () => { dirty = true; return ask("failed"); } };
    },
    async rebase(bytes) {
      const { base, mine, theirs } = await ask("compare", { data: bytes.slice().buffer }), { parts, clash } = picks(base, mine, theirs);
      await ask("rebase", { parts });
      dirty = true;
      return clash ? "You and the model changed the same part. Yours is kept." : null;
    },
    onclose: () => { removeEventListener("message", hear); for (const j of jobs.values()) j.fail(new Error("Closed.")); },
  };
}
