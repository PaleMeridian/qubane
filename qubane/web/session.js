// A file from the chat that stays open in the panel: it follows what the model does to it, and saves what you change by itself.
import { el } from "/md.js";
import { app, dialog, encoded, say } from "/ui.js";

const hash = async (bytes) => [...new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))].map((b) => b.toString(16).padStart(2, "0")).join("");
const live = new Set(); // those that are open

export class Session {
  constructor({ cid, path, get, make, status, keep }) { Object.assign(this, { cid, path, get, make, status, keep, edit: false, timer: null, work: Promise.resolve(), closed: false }); }
  async open(bytes) {
    this.view = await this.make({ changed: () => this.later() });
    try { await this.view.load(bytes, false); } catch (e) { this.view.onclose?.(); throw e; }
    this.known = await hash(bytes);
    this.bytes = bytes;
    live.add(this);
    return this;
  }
  later() { this.status("Editing"); clearTimeout(this.timer); this.timer = setTimeout(() => this.save(), 900); }
  setEdit(on) { this.edit = on; this.view.setEdit(on); if (!on) return this.save(); this.status("Saved"); }
  queue(run) { return (this.work = this.work.then(run, run)); }
  save() { return this.queue(() => this.saveNow()); }
  async saveNow() {
    clearTimeout(this.timer);
    if (this.view.busy?.()) { this.timer = setTimeout(() => this.save(), 500); return true; } // in the middle of a Chinese or Japanese word
    let c = null;
    try {
      for (let turn = 0; turn < 6; turn++) {
        c = await this.view.collect();
        if (!c) { if (!this.view.dirty()) this.status("Saved"); return true; }
        const r = await app.api("POST", "chats/" + this.cid + "/save", { path: this.path, data: await encoded(new Blob([c.data])), before: this.known });
        if (r.saved) { this.known = r.saved; this.bytes = c.data; await c.done(); if (!this.view.dirty()) this.status("Saved"); this.trouble = false; return true; }
        await c.failed?.();
        const bytes = new Uint8Array(await this.get()); // The model changed it in the meantime
        const word = await this.view.rebase(bytes);
        this.known = await hash(bytes);
        if (word) say(word);
      }
      throw new Error("The model keeps changing this file. Yours is saved when it stops.");
    } catch (e) {
      await Promise.resolve(c?.failed?.()).catch(() => {});
      this.status("Not saved");
      if (!this.trouble && !this.closed) say("Your changes aren't saved yet: " + e.message, { name: "Download", do: () => this.keep() });
      this.trouble = true;
      this.why = e.message;
      if (!this.closed) this.timer = setTimeout(() => this.save(), 8000);
      return false;
    }
  }
  refresh({ now, awake } = {}) { // The model may have changed it, or you did elsewhere. now: the hash of what is in it, if that's known
    return this.queue(async () => {
      if (this.closed || this.view.dirty() || this.view.busy?.() || now && now === this.known) return;
      let bytes;
      try { bytes = new Uint8Array(await this.get(awake)); } catch { return; } // deleted, or the container is busy: what you see stays
      const h = await hash(bytes);
      if (h === this.known || this.closed) return;
      if (this.view.dirty() || this.view.busy?.()) return this.later(); // you typed in the meantime: saving puts the two together
      try { await this.view.load(bytes, true); this.known = h; this.bytes = bytes; } catch { /* half written: the next look finds it whole */ }
    });
  }
  now() { return this.queue(async () => { const c = await this.view.collect(); await c?.failed?.(); return c ? c.data : this.bytes; }); } // what is on the page, saved or not
  settled() { return this.work.catch(() => {}); } // a save that is under way needs the document until its end
  async leave() { await this.settled(); return !this.view.dirty() || await this.save() || this.ask(true); } // before it goes away. false: you want to keep it open
  ask(stay) { // what can't be saved isn't thrown away unless you say so. stay: you can also go on with it
    return this.asking ??= new Promise((done) => {
      const pick = (value, name, look = "") => el("button", { class: "button " + look, type: "button", onclick: () => box.close(value) }, name);
      const box = dialog({ title: "Not saved", cls: "small" }, el("div", { class: "inside" }, el("p", {}, "Your last changes to " + this.path.split("/").pop() + " could not be saved: " + this.why),
        el("div", { class: "buttons" }, pick("lose", "Throw them away"), stay && pick("", "Keep it open"), pick("keep", "Download", "main"))));
      box.addEventListener("close", () => done(box.returnValue));
      box.querySelector(".buttons .main").focus();
    }).then(async (chosen) => {
      if (!chosen && stay) return false;
      if (chosen !== "lose") await this.keep();
      if (stay) await this.queue(async () => { clearTimeout(this.timer); await (await this.view.collect())?.done(); await this.view.load(this.bytes, false); this.trouble = false; this.status("Saved"); });
      return true;
    }).finally(() => { this.asking = null; });
  }
  async close() {
    live.delete(this);
    await this.settled();
    if (this.view.dirty()) { this.closed = true; if (!(await this.save())) await this.ask(false); }
    this.closed = true;
    clearTimeout(this.timer);
    this.view.onclose?.();
  }
}
let soon = null, back = null;
export function fileMayDiffer(cid, path, now) { // path: only this one
  if (path) { for (const s of live) if (s.cid === cid && s.path === path) s.refresh({ now }); return; }
  clearTimeout(soon);
  soon = setTimeout(() => { for (const s of live) if (s.cid === cid) s.refresh(); }, 400);
}
addEventListener("focus", () => { clearTimeout(back); back = setTimeout(() => { for (const s of live) s.refresh({ awake: true }); }, 400); }); // you may have changed it with another program
addEventListener("beforeunload", (e) => { for (const s of live) if (s.view.dirty()) { s.save(); e.preventDefault(); } });
