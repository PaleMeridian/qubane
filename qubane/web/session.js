// A file from the chat that stays open in the panel: it follows what Claude does to it, and saves what you change by itself.
import { app, say } from "/ui.js";

const hash = async (bytes) => [...new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))].map((b) => b.toString(16).padStart(2, "0")).join("");
const pack = (bytes) => new Promise((done, fail) => { const r = new FileReader(); r.onload = () => done(r.result.slice(r.result.indexOf(",") + 1)); r.onerror = fail; r.readAsDataURL(new Blob([bytes])); });
const live = new Set(); // those that are open

export class Session {
  constructor({ cid, path, get, make, status }) { Object.assign(this, { cid, path, get, make, status, edit: false, timer: null, work: Promise.resolve(), closed: false }); }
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
        const r = await app.api("POST", "chats/" + this.cid + "/save", { path: this.path, data: await pack(c.data), before: this.known });
        if (r.saved) { this.known = r.saved; this.bytes = c.data; await c.done(); if (!this.view.dirty()) this.status("Saved"); this.trouble = false; return true; }
        await c.failed?.();
        const bytes = new Uint8Array(await this.get()); // Claude changed it in the meantime
        const word = await this.view.rebase(bytes);
        this.known = await hash(bytes);
        if (word) say(word);
      }
      throw new Error("Claude keeps changing this file. Yours is saved when it stops.");
    } catch (e) {
      await Promise.resolve(c?.failed?.()).catch(() => {});
      this.status("Not saved");
      if (!this.trouble && !this.closed) say("Your changes aren't saved yet: " + e.message);
      this.trouble = true;
      if (!this.closed) this.timer = setTimeout(() => this.save(), 8000);
      return false;
    }
  }
  refresh() { // Claude may have changed it
    return this.queue(async () => {
      if (this.closed || this.view.dirty() || this.view.busy?.()) return;
      let bytes;
      try { bytes = new Uint8Array(await this.get()); } catch { return; } // deleted, or the container is busy: what you see stays
      const h = await hash(bytes);
      if (h === this.known || this.closed) return;
      if (this.view.dirty() || this.view.busy?.()) return this.later(); // you typed in the meantime: saving puts the two together
      try { await this.view.load(bytes, true); this.known = h; this.bytes = bytes; } catch { /* half written: the next look finds it whole */ }
    });
  }
  async close() {
    live.delete(this);
    if (this.view.dirty()) { this.closed = true; if (!(await this.save())) say("Your last changes to " + this.path.split("/").pop() + " could not be saved."); }
    this.closed = true;
    clearTimeout(this.timer);
    this.view.onclose?.();
  }
}
let soon = null;
export function fileMayDiffer(cid) { clearTimeout(soon); soon = setTimeout(() => { for (const s of live) if (s.cid === cid) s.refresh(); }, 400); }
addEventListener("beforeunload", (e) => { for (const s of live) if (s.view.dirty()) { s.save(); e.preventDefault(); } });
