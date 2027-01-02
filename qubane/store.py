"""What Qubane remembers about chats and their folders, in one SQLite file."""

import contextlib
import json
import os
import re
import secrets
import sqlite3
import time

FIRST = 12  # the version of this layout
LAYOUT = """
CREATE TABLE chats (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, created REAL NOT NULL, used REAL NOT NULL,
  state TEXT NOT NULL DEFAULT 'new',                -- new, ready (has files), expired
  files_lost INTEGER NOT NULL DEFAULT 0,            -- 1 until someone was told the old files are gone
  model TEXT NOT NULL DEFAULT '',                   -- empty: the one from the settings
  effort TEXT NOT NULL DEFAULT '',                  -- the same
  tools_off TEXT NOT NULL DEFAULT '',               -- a JSON list, empty: the one from the settings
  titled INTEGER NOT NULL DEFAULT 0,                -- 1: it has a title of its own
  tokens INTEGER NOT NULL DEFAULT 0,                -- how full the context was after the last reply
  segment INTEGER NOT NULL DEFAULT 0,               -- goes up each time the chat is summarized
  pending TEXT NOT NULL DEFAULT '[]',               -- blocks that go out with the next message
  working INTEGER NOT NULL DEFAULT 0,               -- 1 while a turn runs, to notice an interruption
  persistent INTEGER NOT NULL DEFAULT 0,            -- 1: the model goes on until it calls finish
  parent TEXT NOT NULL DEFAULT '',                  -- a subagent's chat: the chat it works for
  mode TEXT NOT NULL DEFAULT '',                    -- and what it can reach: none, read, shared or own
  pinned INTEGER NOT NULL DEFAULT 0,
  place TEXT NOT NULL DEFAULT '',                   -- the folder it is in on the page, empty: none
  gpu INTEGER NOT NULL DEFAULT 0,                   -- 1: its container gets the graphics card
  offline INTEGER NOT NULL DEFAULT 0,               -- 1: nothing of it gets to the internet
  packages TEXT NOT NULL DEFAULT '[]',              -- the system packages the model installed
  system TEXT NOT NULL DEFAULT '',                  -- and whether they are saved: changed, saved or lost
  skills TEXT NOT NULL DEFAULT '[]',                -- the skills you started in it
  servers TEXT NOT NULL DEFAULT '{}',               -- the MCP servers it uses: {id: [tools that needn't ask in this chat]}
  paid REAL NOT NULL DEFAULT 0,                     -- dollars, for replies that you pay for one by one
  wrote TEXT NOT NULL DEFAULT '');                  -- the model of the last reply
CREATE TABLE folders (
  chat TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE, name TEXT NOT NULL, kind TEXT NOT NULL,
  path TEXT NOT NULL, level TEXT NOT NULL,
  base TEXT NOT NULL DEFAULT '{}',                  -- "review": what each file was like when the chat first changed it
  drops TEXT NOT NULL DEFAULT '[]',                 -- "review": applied or taken back, but still in the chat's layer
  PRIMARY KEY (chat, name));
CREATE TABLE sent (                                 -- what the model was sent and answered. Never changed
  id INTEGER PRIMARY KEY AUTOINCREMENT, chat TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
  segment INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL);
CREATE TABLE items (                                -- what the page shows
  id INTEGER PRIMARY KEY AUTOINCREMENT, chat TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
  kind TEXT NOT NULL, data TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE places (                               -- folders for chats, only on the page
  id TEXT PRIMARY KEY, name TEXT NOT NULL, made REAL NOT NULL);
CREATE TABLE fill (                                 -- how full the context was after each reply
  chat TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE, at REAL NOT NULL, tokens INTEGER NOT NULL);
CREATE TABLE skills (
  name TEXT PRIMARY KEY, auto TEXT NOT NULL);       -- who may start it: claude (and you), you, off
CREATE TABLE buckets (                              -- memory. Each is one text
  id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, about TEXT NOT NULL DEFAULT '', text TEXT NOT NULL DEFAULT '',
  most INTEGER NOT NULL,                            -- its limit in characters
  everywhere INTEGER NOT NULL DEFAULT 0,            -- 1: all chats use it
  version INTEGER NOT NULL DEFAULT 1, made REAL NOT NULL, changed REAL NOT NULL);
CREATE TABLE bucket_chats (                         -- the chats that use a bucket
  bucket TEXT NOT NULL REFERENCES buckets(id) ON DELETE CASCADE, chat TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE, PRIMARY KEY (bucket, chat));
CREATE TABLE bucket_names (                         -- names that are free again, and the last version the model can have seen
  name TEXT PRIMARY KEY COLLATE NOCASE, version INTEGER NOT NULL);
CREATE TABLE bucket_texts (                         -- what it said before
  id INTEGER PRIMARY KEY AUTOINCREMENT, bucket TEXT NOT NULL REFERENCES buckets(id) ON DELETE CASCADE, text TEXT NOT NULL, at REAL NOT NULL, by TEXT NOT NULL);
CREATE TABLE tasks (                                -- scheduled tasks
  id TEXT PRIMARY KEY, chat TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE, name TEXT NOT NULL, prompt TEXT NOT NULL,
  at REAL, every INTEGER, cron TEXT,                -- one of these: a moment, minutes, or a schedule
  fresh INTEGER NOT NULL DEFAULT 0,                 -- 1: a new chat each time
  frozen INTEGER NOT NULL DEFAULT 0, by TEXT NOT NULL,  -- by: claude or you
  late INTEGER,                                     -- how many seconds late it may still run. NULL: as in the settings, -1: always, -2: the time in the settings
  state TEXT NOT NULL,                              -- active, paused, done, missed
  next REAL, last REAL, last_chat TEXT NOT NULL DEFAULT '', runs INTEGER NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT '', made REAL NOT NULL, ended REAL);
CREATE TABLE servers (                              -- MCP servers. kind: online, with an address, or local, with a command
  id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, kind TEXT NOT NULL, address TEXT NOT NULL,
  always INTEGER NOT NULL DEFAULT 0,                -- 1: on in new chats
  secrets TEXT NOT NULL DEFAULT '{}', auth TEXT NOT NULL DEFAULT '{}', tools TEXT NOT NULL DEFAULT '[]', rules TEXT NOT NULL DEFAULT '{}',
  problem TEXT NOT NULL DEFAULT '', at REAL NOT NULL DEFAULT 0);
CREATE TABLE recent (                               -- folders you shared, to share them again with one click
  kind TEXT NOT NULL, path TEXT NOT NULL, level TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY (kind, path));
CREATE INDEX sent_chat ON sent (chat, segment, id);
CREATE INDEX items_chat ON items (chat, id);
CREATE INDEX fill_chat ON fill (chat, at);
CREATE INDEX tasks_chat ON tasks (chat);
"""
STEPS = ["""
CREATE TABLE spent (                                -- what replies cost that you pay for one by one, for the spending limits
  link TEXT NOT NULL, day TEXT NOT NULL,            -- the connection, and the day on this PC, such as 2026-12-31
  dollars REAL NOT NULL, PRIMARY KEY (link, day));
ALTER TABLE chats ADD COLUMN halted INTEGER NOT NULL DEFAULT 0;  -- 1: you pressed stop, so it doesn't go on by itself
""", """
ALTER TABLE chats ADD COLUMN talked REAL NOT NULL DEFAULT 0;  -- when its last turn began or ended, for the order of the list. used also counts files, terminals and the like
UPDATE chats SET talked = COALESCE((SELECT MAX(created) FROM items WHERE chat = chats.id AND kind IN ('user', 'text')), created);
""", """
ALTER TABLE chats ADD COLUMN memory_gb REAL NOT NULL DEFAULT 0;  -- what its container may use, 0: as in the settings
ALTER TABLE chats ADD COLUMN cpus REAL NOT NULL DEFAULT 0;
""", """
ALTER TABLE chats ADD COLUMN workspace_gb REAL NOT NULL DEFAULT 0;  -- 0: as in the settings
ALTER TABLE chats ADD COLUMN bits32 INTEGER NOT NULL DEFAULT 0;     -- 1: 32-bit programs can run in its container
"""]  # each brings an older file up to date, in the form of LAYOUT. Add new ones at the end, never change old ones, and leave LAYOUT as it is


class Store:
    def __init__(self, data):
        os.makedirs(data, mode=0o700, exist_ok=True)
        self.path = os.path.join(data, "qubane.db")
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            done = db.execute("PRAGMA user_version").fetchone()[0]
            if done > FIRST + len(STEPS):
                raise ValueError("%s was made by a newer version of Qubane, so update Qubane. To go back instead, rename the copy beside it, %s.%d, to qubane.db. Chats since the update are missing then." % (self.path, os.path.basename(self.path), FIRST + len(STEPS)))
            if 0 < done < FIRST:
                raise ValueError("%s is from a version of Qubane before 1.0." % self.path)
            if 0 < done < FIRST + len(STEPS):  # the way back, for the version from before
                self._copy("%s.%d" % (self.path, done))
            for step in STEPS[done - FIRST:] if done else [LAYOUT, *STEPS]:
                for statement in re.sub(r"--.*", "", step).split(";"):
                    if statement.strip():
                        db.execute(statement)
            db.execute("PRAGMA user_version = %d" % (FIRST + len(STEPS)))

    def _copy(self, to):
        with contextlib.closing(sqlite3.connect(self.path)) as now, contextlib.closing(sqlite3.connect(to + ".new")) as copy:
            now.backup(copy)
        os.replace(to + ".new", to)
        os.chmod(to, 0o600)

    @contextlib.contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def children(self, cid):
        with self.db() as db:
            return [r["id"] for r in db.execute("SELECT id FROM chats WHERE parent = ? ORDER BY created", (cid,))]

    def new_chat(self, title, titled=1, parent="", mode=""):
        cid, now = secrets.token_hex(4), time.time()
        with self.db() as db:
            db.execute("INSERT INTO chats (id, title, created, used, talked, titled, parent, mode) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (cid, title, now, now, now, titled, parent, mode))
        return cid

    def chats(self):
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM chats ORDER BY talked DESC")]

    def chat(self, cid):
        with self.db() as db:
            row = db.execute("SELECT * FROM chats WHERE id = ?", (cid,)).fetchone()
        return dict(row) if row else None

    def update(self, cid, **values):
        with self.db() as db:
            for key, value in values.items():
                assert key in ("title", "used", "talked", "state", "files_lost", "model", "effort", "tools_off", "titled", "tokens", "segment", "pending", "working", "persistent", "pinned", "place", "gpu", "memory_gb", "cpus", "workspace_gb", "bits32", "offline", "servers", "system", "packages", "skills", "wrote", "halted")
                db.execute("UPDATE chats SET %s = ? WHERE id = ?" % key, (value, cid))

    def move_used(self, first, last, by):
        """The clock was set: what was used between these moments gets the time it has now. An untouched chat stays one."""
        with self.db() as db:
            db.execute("UPDATE chats SET used = used + ? WHERE used BETWEEN ? AND ? AND used != created", (by, first, last))

    def spend(self, cid, tokens, cost):
        """Count one reply: what you paid for it, and how full the context was after it. No tokens: only the cost."""
        with self.db() as db:
            db.execute("UPDATE chats SET paid = paid + ? WHERE id = ?", (cost or 0, cid))
            if tokens:
                db.execute("INSERT INTO fill (chat, at, tokens) SELECT id, ?, ? FROM chats WHERE id = ?", (time.time(), tokens, cid))

    def pay(self, link, day, dollars):
        """Count what a reply cost for its connection. Several can come at the same moment."""
        with self.db() as db:
            db.execute("INSERT INTO spent (link, day, dollars) VALUES (?, ?, ?) ON CONFLICT (link, day) DO UPDATE SET dollars = dollars + excluded.dollars", (link, day, dollars))

    def paid(self, link, since):
        """What a connection has cost from this day on."""
        with self.db() as db:
            return db.execute("SELECT coalesce(sum(dollars), 0) FROM spent WHERE link = ? AND day >= ?", (link, since)).fetchone()[0]

    def cost(self, cid):
        with self.db() as db:
            return db.execute("SELECT coalesce(sum(paid), 0) FROM chats WHERE id = ? OR parent = ?", (cid, cid)).fetchone()[0]

    def fill(self, cid, most=200):
        """How the context filled up: at most this many moments, with the last one always among them."""
        with self.db() as db:
            rows = [[r["at"], r["tokens"]] for r in db.execute("SELECT at, tokens FROM fill WHERE chat = ? ORDER BY at", (cid,))]
        step = -(-len(rows) // most) or 1
        return rows[::-1][::step][::-1]

    def places(self):
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT id, name FROM places ORDER BY made DESC, rowid DESC")]

    def set_place(self, pid, name):
        """Make a folder for chats, or give it another name."""
        with self.db() as db:
            db.execute("INSERT INTO places (id, name, made) VALUES (?, ?, ?) ON CONFLICT (id) DO UPDATE SET name = excluded.name", (pid, name, time.time()))

    def delete_place(self, pid, only_empty=False):
        """Delete a folder for chats. The chats in it stay. Returns whether it was deleted."""
        with self.db() as db:
            if only_empty and db.execute("SELECT 1 FROM chats WHERE place = ?", (pid,)).fetchone():
                return False
            db.execute("UPDATE chats SET place = '' WHERE place = ?", (pid,))
            return db.execute("DELETE FROM places WHERE id = ?", (pid,)).rowcount > 0

    def search(self, text):
        """The chats where this text stands in a message, each with the newest place. Upper and lower case are the same."""
        text, found = text.casefold(), {}
        with self.db() as db:
            db.create_function("has", 1, lambda t: t is not None and text in t.decode("utf-8", "replace").casefold(), deterministic=True)
            db.text_factory = lambda raw: raw.decode("utf-8", "replace")  # a text may end in half an emoji
            for r in db.execute("""SELECT items.chat, max(items.id), json_extract(items.data, '$.text') AS text FROM items JOIN chats ON chats.id = items.chat
                                   WHERE items.kind IN ('user', 'text') AND chats.parent = '' AND has(CAST(json_extract(items.data, '$.text') AS BLOB)) GROUP BY items.chat"""):
                line = " ".join(r["text"].split())
                at = line.rfind(" ", 0, max(0, line.casefold().find(text) - 30)) + 1
                found[r["chat"]] = ("…" if at else "") + line[at:at + 110] + ("…" if len(line) > at + 110 else "")
        return found

    def delete_chat(self, cid):
        with self.db() as db:
            db.execute("DELETE FROM chats WHERE id = ?", (cid,))

    # -- the conversation

    def items(self, cid):
        with self.db() as db:
            return [dict(id=r["id"], kind=r["kind"], data=json.loads(r["data"]), created=r["created"])
                    for r in db.execute("SELECT * FROM items WHERE chat = ? ORDER BY id", (cid,))]

    def held(self):
        """Waiting messages that somebody was changing."""
        with self.db() as db:
            return [dict(id=r["id"], kind="user", data=json.loads(r["data"])) for r in db.execute("SELECT id, data FROM items WHERE kind = 'user' AND instr(data, '\"held\": true')")]

    def add_item(self, cid, kind, data):
        now = time.time()
        with self.db() as db:
            n = db.execute("INSERT INTO items (chat, kind, data, created) VALUES (?, ?, ?, ?)", (cid, kind, json.dumps(data), now)).lastrowid
        return dict(id=n, kind=kind, data=data, created=now)

    def save_item(self, item):
        with self.db() as db:
            db.execute("UPDATE items SET kind = ?, data = ? WHERE id = ?", (item["kind"], json.dumps(item["data"]), item["id"]))

    def delete_item(self, cid, n):
        with self.db() as db:
            db.execute("DELETE FROM items WHERE chat = ? AND id = ?", (cid, n))

    def sent(self, cid, segment):
        with self.db() as db:
            return [{"role": r["role"], "content": json.loads(r["content"])}
                    for r in db.execute("SELECT role, content FROM sent WHERE chat = ? AND segment = ? ORDER BY id", (cid, segment))]

    def add_sent(self, cid, part, rows, items=(), **chat):
        """Add messages to what was sent, together with everything that has to change at the same moment."""
        with self.db() as db:
            for role, content in rows:
                db.execute("INSERT INTO sent (chat, segment, role, content) VALUES (?, ?, ?, ?)", (cid, part, role, json.dumps(content)))
            last = db.execute("SELECT max(id) FROM items WHERE chat = ?", (cid,)).fetchone()[0]
            if items and items[-1]["id"] != last or len({i["id"] for i in items}) > 1 and items[-1]["id"] - items[0]["id"] != len(items) - 1:
                for item in items:  # something came after them: move them to the end
                    db.execute("DELETE FROM items WHERE id = ?", (item["id"],))
                    item["id"] = db.execute("INSERT INTO items (chat, kind, data, created) VALUES (?, ?, ?, ?)",
                                            (cid, item["kind"], json.dumps(item["data"]), item["created"])).lastrowid
            for item in items:
                db.execute("UPDATE items SET data = ? WHERE id = ?", (json.dumps(item["data"]), item["id"]))
            for key, value in chat.items():
                assert key in ("pending", "tokens", "segment", "working")
                db.execute("UPDATE chats SET %s = ? WHERE id = ?" % key, (value, cid))

    def rewind(self, cid, segment, row, item, **chat):
        """Forget everything from one message on: what was sent from that row on, later summaries, and what the page shows."""
        with self.db() as db:
            db.execute("DELETE FROM sent WHERE chat = ? AND segment > ?", (cid, segment))
            db.execute("DELETE FROM sent WHERE id IN (SELECT id FROM sent WHERE chat = ? AND segment = ? ORDER BY id LIMIT -1 OFFSET ?)", (cid, segment, row))
            db.execute("DELETE FROM items WHERE chat = ? AND id >= ?", (cid, item))
            db.execute("UPDATE chats SET segment = ? WHERE id = ?", (segment, cid))
            for key, value in chat.items():
                assert key in ("pending", "tokens", "segment", "working")
                db.execute("UPDATE chats SET %s = ? WHERE id = ?" % key, (value, cid))

    # -- skills

    def skill_autos(self):
        with self.db() as db:
            return {r["name"]: r["auto"] for r in db.execute("SELECT name, auto FROM skills")}

    def set_skill_auto(self, name, auto):
        with self.db() as db:
            db.execute("DELETE FROM skills WHERE name = ?", (name,))
            if auto:
                db.execute("INSERT INTO skills (name, auto) VALUES (?, ?)", (name, auto))

    def rename_skill(self, old, new):
        with self.db() as db:
            db.execute("DELETE FROM skills WHERE name = ?", (new,))
            db.execute("UPDATE skills SET name = ? WHERE name = ?", (new, old))

    # -- memory

    def buckets(self):
        with self.db() as db:
            uses = {}
            for r in db.execute("SELECT bucket, chat FROM bucket_chats ORDER BY rowid"):
                uses.setdefault(r["bucket"], []).append(r["chat"])
            return [dict({k: r[k] for k in r.keys() if k != "chat"}, chats=uses.get(r["id"], [])) for r in db.execute("SELECT * FROM buckets ORDER BY everywhere DESC, name COLLATE NOCASE")]

    def use_bucket(self, bid, cid, on):
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO bucket_chats VALUES (?, ?)" if on else "DELETE FROM bucket_chats WHERE bucket = ? AND chat = ?", (bid, cid))

    def add_bucket(self, bid, name, about, most):
        now = time.time()
        with self.db() as db:
            db.execute("INSERT INTO buckets (id, name, about, most, made, changed, version) VALUES (?, ?, ?, ?, ?, ?, 1 + coalesce((SELECT version FROM bucket_names WHERE name = ?), 0))", (bid, name, about, most, now, now, name))

    def set_bucket(self, bid, by="", **values):
        """Change a bucket. What the model is told about gets the next version number, and an old text is kept for a while."""
        with self.db() as db:
            old = db.execute("SELECT * FROM buckets WHERE id = ?", (bid,)).fetchone()
            if old and "text" in values and values["text"] != old["text"]:
                db.execute("INSERT INTO bucket_texts (bucket, text, at, by) VALUES (?, ?, ?, ?)", (bid, old["text"], time.time(), by))
                db.execute("DELETE FROM bucket_texts WHERE bucket = ? AND id NOT IN (SELECT id FROM bucket_texts WHERE bucket = ? ORDER BY id DESC LIMIT 30)", (bid, bid))
                db.execute("UPDATE buckets SET changed = ? WHERE id = ?", (time.time(), bid))
            if old and any(k in values and values[k] != old[k] for k in ("text", "name", "about", "most")):
                name = values.get("name", old["name"])
                if name.casefold() != old["name"].casefold():
                    db.execute("REPLACE INTO bucket_names VALUES (?, ?)", (old["name"], old["version"]))
                db.execute("UPDATE buckets SET version = 1 + max(version, coalesce((SELECT version FROM bucket_names WHERE name = ?), 0)) WHERE id = ?", (name, bid))
            for key, value in values.items():
                assert key in ("name", "about", "text", "most", "everywhere")
                db.execute("UPDATE buckets SET %s = ? WHERE id = ?" % key, (value, bid))

    def bucket_texts(self, bid):
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT id, text, at, by FROM bucket_texts WHERE bucket = ? ORDER BY id DESC", (bid,))]

    def delete_bucket(self, bid):
        with self.db() as db:
            db.execute("REPLACE INTO bucket_names SELECT name, version FROM buckets WHERE id = ?", (bid,))
            db.execute("DELETE FROM buckets WHERE id = ?", (bid,))

    # -- MCP servers

    def servers(self):
        with self.db() as db:
            return [dict(r, **{k: json.loads(r[k]) for k in ("secrets", "auth", "tools", "rules")}) for r in db.execute("SELECT * FROM servers ORDER BY name COLLATE NOCASE")]

    def set_server(self, sid, **values):
        """Change a server, or add it when there is none with this ID."""
        with self.db() as db:
            for key in values:
                assert key in ("name", "kind", "address", "always", "secrets", "auth", "tools", "rules", "problem", "at")
            values = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in values.items()}
            if db.execute("SELECT 1 FROM servers WHERE id = ?", (sid,)).fetchone():
                db.execute("UPDATE servers SET %s WHERE id = ?" % ", ".join(k + " = ?" for k in values), (*values.values(), sid))
            elif "address" in values:
                db.execute("INSERT INTO servers (id, %s) VALUES (?%s)" % (", ".join(values), ", ?" * len(values)), (sid, *values.values()))

    def delete_server(self, sid):
        with self.db() as db:
            db.execute("DELETE FROM servers WHERE id = ?", (sid,))

    # -- scheduled tasks

    def tasks(self, **where):
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM tasks%s ORDER BY made" % (" WHERE " + " AND ".join("%s = ?" % k for k in where) if where else ""), tuple(where.values()))]

    def add_task(self, **values):
        with self.db() as db:
            db.execute("INSERT INTO tasks (%s) VALUES (%s)" % (", ".join(values), ", ".join("?" * len(values))), tuple(values.values()))

    def set_task(self, tid, **values):
        with self.db() as db:
            for key, value in values.items():
                assert key in ("name", "prompt", "at", "every", "cron", "fresh", "frozen", "late", "state", "next", "last", "last_chat", "runs", "note", "ended", "by")
                db.execute("UPDATE tasks SET %s = ? WHERE id = ?" % key, (value, tid))

    def delete_task(self, tid):
        with self.db() as db:
            db.execute("DELETE FROM tasks WHERE id = ?", (tid,))

    def users_of(self, folder):
        """The chats that share this folder, or something in it. Not those whose own files were deleted because nobody used them."""
        with self.db() as db:
            return [r[0] for r in db.execute("SELECT DISTINCT chat FROM folders JOIN chats ON chats.id = chat WHERE state != 'expired' AND kind = 'linux' AND (path = ? OR substr(path, 1, ?) = ?)", (folder, len(folder) + 1, folder + "/"))]

    def has_tasks(self, cid, once_before=None, paused=False):
        """Does this chat have something planned? once_before: only what runs once, before this moment. paused: count what you paused, too."""
        with self.db() as db:
            return bool(db.execute("SELECT 1 FROM tasks WHERE chat = ? AND (state = 'active' OR ? AND state = 'paused') AND (? IS NULL OR at IS NOT NULL AND next < ?)", (cid, paused, once_before, once_before)).fetchone())

    def folders(self, cid):
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT name, kind, path, level, drops FROM folders WHERE chat = ? ORDER BY rowid", (cid,))]

    def add_folder(self, cid, name, kind, path, level):
        with self.db() as db:
            db.execute("INSERT INTO folders (chat, name, kind, path, level, drops) VALUES (?, ?, ?, ?, ?, '[\"\"]')", (cid, name, kind, path, level))

    def set_level(self, cid, name, level):
        with self.db() as db:
            db.execute("UPDATE folders SET level = ?, drops = '[\"\"]' WHERE chat = ? AND name = ? AND level != ?", (level, cid, name, level))

    def recent(self):
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT kind, path, level FROM recent ORDER BY at DESC, rowid DESC LIMIT 30")]

    def remember_folder(self, kind, path, level):
        with self.db() as db:
            if kind == "windows":  # the same folder, however it was written
                db.execute("DELETE FROM recent WHERE kind = ? AND path = ? COLLATE NOCASE", (kind, path))
            db.execute("REPLACE INTO recent VALUES (?, ?, ?, ?)", (kind, path, level, time.time()))

    def forget_folder(self, path):
        with self.db() as db:
            db.execute("DELETE FROM recent WHERE path = ?", (path,))

    def base(self, cid, name):
        with self.db() as db:
            row = db.execute("SELECT base FROM folders WHERE chat = ? AND name = ?", (cid, name)).fetchone()
        return json.loads(row["base"]) if row else {}

    def set_drops(self, cid, name, drops):
        with self.db() as db:
            db.execute("UPDATE folders SET drops = ? WHERE chat = ? AND name = ?", (json.dumps(drops), cid, name))

    def set_base(self, cid, name, base):
        with self.db() as db:
            db.execute("UPDATE folders SET base = ? WHERE chat = ? AND name = ?", (json.dumps(base), cid, name))

    def delete_folder(self, cid, name):
        with self.db() as db:
            db.execute("DELETE FROM folders WHERE chat = ? AND name = ?", (cid, name))
