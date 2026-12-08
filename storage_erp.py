"""Chats, memories and shared items in the ERP DocTypes (CHAT_STORE=erp). Same functions as storage.py.
Every call is made as the signed-in person, so the ERP's owner-only rules decide what can be read or changed.
Sign-in sessions stay in storage.py."""
import http.cookiejar
import json
import re
import time
import uuid

import requests

import auth
import config

CHAT, MESSAGE, MEMORY, SHARE = "RAG Chat", "RAG Message", "RAG Memory", "RAG Share"
MAX_MEMORIES = 30
_ID = re.compile(r"[0-9a-f]{32}")

# One kept-open connection for everyone. It must never remember a cookie: that would be another person's sign-in.
_http = requests.Session()
_http.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))


class StoreError(RuntimeError):
    pass


def _call(method, path, ok_missing=False, **kw):
    erp = auth.CALLER.get()
    if not erp:   # never fall back to the API key: records would belong to the wrong person
        raise StoreError("no signed-in user for chat storage")
    headers = erp.get("headers") or {"Cookie": "; ".join(f"{k}={v}" for k, v in erp["cookies"].items())}
    for attempt in (1, 2):
        r = _http.request(method, config.FRAPPE_URL + path, headers=headers, timeout=60, **kw)
        if r.ok:
            return r.json()
        if attempt == 1 and "TimestampMismatchError" in r.text:   # the title or summary was being written too
            continue
        break
    if ok_missing and r.status_code in (403, 404):
        me = _http.get(config.FRAPPE_URL + "/api/method/frappe.auth.get_logged_user", headers=headers, timeout=30)
        if me.ok and me.json().get("message") not in (None, "Guest"):
            return None   # signed in, but this record is not theirs
        raise auth.SessionExpired()
    if r.status_code in (401, 403):
        me = _http.get(config.FRAPPE_URL + "/api/method/frappe.auth.get_logged_user", headers=headers, timeout=30)
        if not me.ok or me.json().get("message") in (None, "Guest"):
            raise auth.SessionExpired()
        raise auth.NotPermitted()
    raise StoreError(f"chat storage: {method} {path} -> {r.status_code} {r.text[:300]}")


def _list(doctype, fields, filters=(), order="creation asc", limit=5000):
    return _call("GET", f"/api/resource/{doctype}", params={
        "fields": json.dumps(["name", *fields]), "filters": json.dumps(list(filters)), "order_by": order,
        "limit_page_length": limit})["data"]


def _create(doctype, data):
    return _call("POST", f"/api/resource/{doctype}", json=data)["data"]


def _update(doctype, name, data):
    _call("PUT", f"/api/resource/{doctype}/{name}", json=data)


def _erase(doctype, name, blank):
    """The ERP keeps a copy of every deleted record that System Managers can read: empty it first."""
    _update(doctype, name, blank)
    _call("DELETE", f"/api/resource/{doctype}/{name}")


def _number(ts):
    return int(round(ts * 1000))   # the page and the AI refer to memories and shares by a number


def _mine(user):
    return [["owner", "=", user]]


# ------------------------------------------------------------------ long-term memory
def _memories(user):
    return _list(MEMORY, ["memory_text", "saved_ts"], _mine(user), "saved_ts asc")


def list_memories(user):
    return [{"id": _number(m["saved_ts"]), "text": m["memory_text"], "created": m["saved_ts"]} for m in _memories(user)]


def add_memory(user, text):
    text = " ".join(text.split())[:300]
    if not text:
        return None
    have = _memories(user)
    if any((m["memory_text"] or "").lower() == text.lower() for m in have):
        return text
    _create(MEMORY, {"memory_text": text, "saved_ts": time.time()})
    for m in have[:max(0, len(have) + 1 - MAX_MEMORIES)]:
        _erase(MEMORY, m["name"], {"memory_text": ""})
    return text


def delete_memory(user, mid):
    for m in _memories(user):
        if _number(m["saved_ts"]) == mid:
            _erase(MEMORY, m["name"], {"memory_text": ""})


def clear_memories(user):
    for m in _memories(user):
        _erase(MEMORY, m["name"], {"memory_text": ""})


# ------------------------------------------------------------------ conversations
def _chat(cid):
    if not _ID.fullmatch(cid or ""):
        return None
    got = _call("GET", f"/api/resource/{CHAT}/{cid}", ok_missing=True)
    return got and got["data"]


def create_conversation(user, title="New chat"):
    cid, now = uuid.uuid4().hex, time.time()
    _create(CHAT, {"chat_id": cid, "title": title, "updated_ts": now})
    return {"id": cid, "title": title, "created": now, "updated": now}


def _summary_of(c):
    return {"id": c["name"], "title": c["title"], "created": c["updated_ts"], "updated": c["updated_ts"]}


def list_conversations(user):
    return [_summary_of(c) for c in _list(CHAT, ["title", "updated_ts"], _mine(user), "updated_ts desc", 200)]


def get_conversation(cid, user):
    c = _chat(cid)
    return _summary_of(c) if c and (c.get("owner") or "").lower() == user.lower() else None


def rename(cid, user, title):
    if get_conversation(cid, user):
        _update(CHAT, cid, {"title": title.strip()[:80] or "New chat"})


def delete(cid, user):
    if not get_conversation(cid, user):
        return
    for m in _list(MESSAGE, [], [["chat", "=", cid]]):
        _erase(MESSAGE, m["name"], {"content": "", "intent": "", "payload": "", "question": "", "query_sql": ""})
    _erase(CHAT, cid, {"title": "deleted", "chat_state": "", "summary": ""})


def get_state(cid):
    c = _chat(cid)
    return json.loads(c["chat_state"]) if c and c.get("chat_state") else None


def set_state(cid, state):
    _update(CHAT, cid, {"chat_state": json.dumps(state, default=str)})


def get_summary(cid):
    c = _chat(cid)
    return (c.get("summary") or "", c.get("summarized_upto") or 0) if c else ("", 0)


def set_summary(cid, summary, upto):
    _update(CHAT, cid, {"summary": summary, "summarized_upto": upto})


def add_message(cid, role, content, intent=None, rows=None, question=None, sql=None):
    now = time.time()
    last = _list(MESSAGE, ["msg_no"], [["chat", "=", cid]], "msg_no desc", 1)
    _create(MESSAGE, {"chat": cid, "msg_no": (last[0]["msg_no"] if last else 0) + 1, "msg_role": role, "content": content,
                      "intent": intent, "payload": json.dumps(rows, default=str) if rows else None, "question": question,
                      "query_sql": sql, "sent_ts": now})
    _update(CHAT, cid, {"updated_ts": now})


def get_messages(cid):
    """Caller must already have verified ownership via get_conversation()."""
    out = []
    for m in _list(MESSAGE, ["msg_no", "msg_role", "content", "intent", "payload", "question", "query_sql", "sent_ts"],
                   [["chat", "=", cid]], "msg_no asc"):
        d = {"id": m["msg_no"], "conv_id": cid, "role": m["msg_role"], "content": m["content"] or "", "intent": m["intent"] or None,
             "question": m["question"] or None, "created": m["sent_ts"], "sql": m["query_sql"] or None}
        loaded = json.loads(m["payload"]) if m["payload"] else []
        if isinstance(loaded, dict):
            d["sections"], d["rows"], d["options"] = loaded.get("sections", []), [], loaded.get("options")
        else:
            d["rows"] = loaded
        out.append(d)
    return out


# ------------------------------------------------------------------ shared with the admin
def add_share(from_user, from_name, kind, title, messages):
    made = _create(SHARE, {"from_user": from_user, "from_name": from_name, "kind": kind, "title": title[:80],
                           "messages": json.dumps(messages, default=str), "shared_ts": time.time(), "removed": 0})
    try:
        for admin in sorted(config.ADMINS - {from_user.lower()}):
            _call("POST", "/api/method/frappe.share.add",
                  data={"doctype": SHARE, "name": made["name"], "user": admin, "read": 1, "write": 1})
    except Exception:
        _erase(SHARE, made["name"], {"title": "deleted", "messages": ""})   # nobody would ever receive it
        raise


def _shares():
    return _list(SHARE, ["from_user", "from_name", "kind", "title", "shared_ts"], [["removed", "=", 0]], "shared_ts desc", 200)


def _share_row(s):
    return {"id": _number(s["shared_ts"]), "from_user": s["from_user"], "from_name": s["from_name"], "kind": s["kind"],
            "title": s["title"], "created": s["shared_ts"]}


def list_shares():
    return [_share_row(s) for s in _shares()]


def get_share(sid):
    for s in _shares():
        if _number(s["shared_ts"]) == sid:
            full = _call("GET", f"/api/resource/{SHARE}/{s['name']}")["data"]
            return {**_share_row(s), "messages": json.loads(full["messages"] or "[]")}
    return None


def delete_share(sid):
    """The admin does not own a received item, so it is emptied and hidden, not deleted."""
    for s in _shares():
        if _number(s["shared_ts"]) == sid:
            _update(SHARE, s["name"], {"removed": 1, "messages": "", "title": "removed"})


FUNCTIONS = ("list_memories add_memory delete_memory clear_memories create_conversation list_conversations get_conversation rename "
             "delete get_state set_state get_summary set_summary add_message get_messages add_share list_shares get_share delete_share").split()
