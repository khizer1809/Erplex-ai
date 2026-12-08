"""SQLite storage: per-user conversations (ChatGPT-style history) and login sessions. File: data/chats.db.
With CHAT_STORE=erp the server replaces everything but the sessions with storage_erp.py."""
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
import uuid

import config

DB_PATH = os.path.join(config.DATA_DIR, "chats.db")
SESSION_TTL = 8 * 3600


def _conn():
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    return c


def init():
    with _conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS conversations (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conv_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            role TEXT NOT NULL, content TEXT NOT NULL, intent TEXT, rows_json TEXT, question TEXT, created REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conv_id, id);
        CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY, user TEXT NOT NULL, full_name TEXT, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT NOT NULL, text TEXT NOT NULL, created REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_mem_user ON memories(user, id);
        CREATE TABLE IF NOT EXISTS shares (
            id INTEGER PRIMARY KEY AUTOINCREMENT, from_user TEXT NOT NULL, from_name TEXT, kind TEXT NOT NULL,
            title TEXT NOT NULL, messages TEXT NOT NULL, created REAL NOT NULL);
        """)
        for ddl in ("ALTER TABLE messages ADD COLUMN sql TEXT",          # SQL kept server-side only
                    "ALTER TABLE conversations ADD COLUMN summary TEXT",             # rolling summary of older messages
                    "ALTER TABLE conversations ADD COLUMN summarized_upto INTEGER DEFAULT 0",  # last message id in the summary
                    "ALTER TABLE conversations ADD COLUMN user TEXT",    # owner of the conversation
                    "ALTER TABLE conversations ADD COLUMN state TEXT"):   # current filters + recent turns (context.py)
            try:
                c.execute(ddl)
            except sqlite3.OperationalError:
                pass
        c.execute("CREATE INDEX IF NOT EXISTS idx_conv_user ON conversations(user, updated)")
        c.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))


def use(store):
    """Called when the server starts. "erp": chats, memories and shares go to the ERP; sign-in sessions stay here."""
    if store == "erp":
        import storage_erp
        globals().update({name: getattr(storage_erp, name) for name in storage_erp.FUNCTIONS})


# ------------------------------------------------------------------ login sessions
def _h(token):
    return hashlib.sha256(token.encode()).hexdigest()   # only the hash is stored


def create_session(user, full_name):
    token = secrets.token_urlsafe(32)
    with _conn() as c:
        c.execute("INSERT INTO sessions VALUES (?,?,?,?)", (_h(token), user, full_name, time.time() + SESSION_TTL))
    return token


def get_session(token):
    with _conn() as c:
        r = c.execute("SELECT * FROM sessions WHERE token_hash=?", (_h(token),)).fetchone()
        if not r:
            return None
        if r["expires"] < time.time():
            c.execute("DELETE FROM sessions WHERE token_hash=?", (_h(token),))
            return None
        return dict(r)


def delete_session(token):
    with _conn() as c:
        c.execute("DELETE FROM sessions WHERE token_hash=?", (_h(token),))


# ------------------------------------------------------------------ long-term memory (private to each user)
MAX_MEMORIES = 30


def add_memory(user, text):
    """Saves a standing instruction/preference. Duplicates are ignored; the oldest is dropped beyond MAX_MEMORIES."""
    text = " ".join(text.split())[:300]
    if not text:
        return None
    with _conn() as c:
        if c.execute("SELECT 1 FROM memories WHERE user=? AND lower(text)=lower(?)", (user, text)).fetchone():
            return text
        c.execute("INSERT INTO memories (user, text, created) VALUES (?,?,?)", (user, text, time.time()))
        c.execute("DELETE FROM memories WHERE user=? AND id NOT IN (SELECT id FROM memories WHERE user=? ORDER BY id DESC LIMIT ?)",
                  (user, user, MAX_MEMORIES))
    return text


def list_memories(user):
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT id, text, created FROM memories WHERE user=? ORDER BY id", (user,))]


def delete_memory(user, mid):
    with _conn() as c:
        c.execute("DELETE FROM memories WHERE user=? AND id=?", (user, mid))


def clear_memories(user):
    with _conn() as c:
        c.execute("DELETE FROM memories WHERE user=?", (user,))


def forget(user, reply):
    """Deletes this user's memories with the IDs the router named, e.g. "12" or "[12], [15]". Anything that is not
    purely a list of numbers deletes nothing. Returns the removed texts."""
    if not re.fullmatch(r"[\[\]\d,.\s]+", reply):
        return []
    ids = {int(n) for n in re.findall(r"\d+", reply)}
    gone = []
    for m in list_memories(user):
        if m["id"] in ids:
            delete_memory(user, m["id"])
            gone.append(m["text"])
    return gone


# ------------------------------------------------------------------ conversation state (caller has verified ownership)
def get_state(cid):
    with _conn() as c:
        r = c.execute("SELECT state FROM conversations WHERE id=?", (cid,)).fetchone()
        return json.loads(r["state"]) if r and r["state"] else None


def set_state(cid, state):
    with _conn() as c:
        c.execute("UPDATE conversations SET state=? WHERE id=?", (json.dumps(state, default=str), cid))


# ------------------------------------------------------------------ rolling conversation summary (context window)
def get_summary(cid):
    with _conn() as c:
        r = c.execute("SELECT summary, summarized_upto FROM conversations WHERE id=?", (cid,)).fetchone()
        return (r["summary"] or "", r["summarized_upto"] or 0) if r else ("", 0)


def set_summary(cid, summary, upto):
    with _conn() as c:
        c.execute("UPDATE conversations SET summary=?, summarized_upto=? WHERE id=?", (summary, upto, cid))


# ------------------------------------------------------------------ shared with the admin (a copy, as it was when shared)
def add_share(from_user, from_name, kind, title, messages):
    with _conn() as c:
        c.execute("INSERT INTO shares (from_user, from_name, kind, title, messages, created) VALUES (?,?,?,?,?,?)",
                  (from_user, from_name, kind, title[:80], json.dumps(messages, default=str), time.time()))


def list_shares():
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT id, from_user, from_name, kind, title, created FROM shares ORDER BY id DESC LIMIT 200")]


def get_share(sid):
    with _conn() as c:
        r = c.execute("SELECT * FROM shares WHERE id=?", (sid,)).fetchone()
        return {**dict(r), "messages": json.loads(r["messages"])} if r else None


def delete_share(sid):
    with _conn() as c:
        c.execute("DELETE FROM shares WHERE id=?", (sid,))


# ------------------------------------------------------------------ conversations (always scoped to a user)
def create_conversation(user, title="New chat"):
    cid, now = uuid.uuid4().hex, time.time()
    with _conn() as c:
        c.execute("INSERT INTO conversations (id, title, created, updated, user) VALUES (?,?,?,?,?)", (cid, title, now, now, user))
    return {"id": cid, "title": title, "created": now, "updated": now}


def list_conversations(user):
    with _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT id, title, created, updated FROM conversations WHERE user=? ORDER BY updated DESC LIMIT 200", (user,))]


def get_conversation(cid, user):
    """Returns the conversation only if it belongs to `user`."""
    with _conn() as c:
        r = c.execute("SELECT id, title, created, updated FROM conversations WHERE id=? AND user=?", (cid, user)).fetchone()
        return dict(r) if r else None


def rename(cid, user, title):
    with _conn() as c:
        c.execute("UPDATE conversations SET title=? WHERE id=? AND user=?", (title.strip()[:80] or "New chat", cid, user))


def delete(cid, user):
    with _conn() as c:
        c.execute("DELETE FROM conversations WHERE id=? AND user=?", (cid, user))


def add_message(cid, role, content, intent=None, rows=None, question=None, sql=None):
    now = time.time()
    with _conn() as c:
        c.execute("INSERT INTO messages (conv_id, role, content, intent, rows_json, question, created, sql) VALUES (?,?,?,?,?,?,?,?)",
                  (cid, role, content, intent, json.dumps(rows, default=str) if rows else None, question, now, sql))
        c.execute("UPDATE conversations SET updated=? WHERE id=?", (now, cid))


def get_messages(cid):
    """Caller must already have verified ownership via get_conversation()."""
    with _conn() as c:
        out = []
        for r in c.execute("SELECT * FROM messages WHERE conv_id=? ORDER BY id", (cid,)):
            d = dict(r)
            loaded = json.loads(d.pop("rows_json")) if d.get("rows_json") else []
            if isinstance(loaded, dict):          # a sectioned report: several tables, one per value
                d["sections"], d["rows"], d["options"] = loaded.get("sections", []), [], loaded.get("options")
            else:
                d["rows"] = loaded
            out.append(d)  # includes "sql"; the API layer strips it before replying to the browser
        return out
