"""Chatbot backend. Run: python -m uvicorn server:app --port 8008
Auth: POST /auth/login (ERP username+password, checked against the ERP's standard login) -> bearer token.
Every /ask and /chats call needs the token; conversations are private to each user."""
import os
import re
import threading
import time
from collections import defaultdict, deque

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

import auth
import config
import context
import fields
import llm
import rag
import refresh
import schedules
import search
import sql_guard
import storage

storage.init()
search.warm_up()   # takes up to a minute
app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=[config.FRAPPE_URL],
                   allow_methods=["POST", "GET", "PATCH", "DELETE"], allow_headers=["*"],
                   allow_private_network=True)  # Chrome PNA: public HTTPS page -> localhost

DEFAULT_TITLE = "New chat"
_hits = defaultdict(deque)


def limited(key, limit, window):
    """Sliding-window rate limit (in memory)."""
    now = time.time()
    q = _hits[key]
    while q and q[0] < now - window:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    return False


def _end_session(token):
    storage.delete_session(token)
    cookies = auth.SESSIONS.pop(token, None)
    if cookies:
        auth.erp_logout(cookies)


def clean_edit(e):
    """Only the parts the Edit report panel may send, as short lists of short strings."""
    names = lambda k: [str(x)[:120] for x in (e.get(k) if isinstance(e.get(k), list) else [])[:12]]
    return {"group_by": names("group_by"), "fields": names("fields"), "filters": names("filters"), "keep_date": e.get("keep_date") is not False,
            "columns": [str(x)[:120] for x in e["columns"][:60]] if isinstance(e.get("columns"), list) else None,
            "sort": names("sort")[:2]}


def current_user(authorization: str = Header(default="")):
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Please sign in")
    token = authorization[7:].strip()
    s = storage.get_session(token)
    cookies = auth.SESSIONS.get(token)
    if not s or cookies is None or not auth.allowed(s["user"]):
        _end_session(token)
        raise HTTPException(401, "Your session has expired. Please sign in again")
    return {**s, "token": token, "erp": {"user": s["user"], "cookies": cookies}}


async def signed_in(s=Depends(current_user)):
    """current_user, plus: chat storage made during this request acts as this person.
    (async, so that the setting reaches the request's own thread)"""
    auth.CALLER.set(s["erp"])
    return s


@app.on_event("startup")
def use_chat_store():
    storage.use(config.CHAT_STORE)


@app.exception_handler(auth.SessionExpired)
def session_expired(request: Request, error):
    _end_session(request.headers.get("authorization", "")[7:].strip())
    return JSONResponse({"detail": "Your ERP session has expired. Please sign in again"}, 401)


@app.exception_handler(auth.NotPermitted)
def not_permitted(request: Request, error):
    return JSONResponse({"detail": "Your ERP account is not allowed to save or read chats (it needs the Report Users role)"}, 403)


AI_DOWN = "The AI service is unavailable right now. Please try again in a few minutes."


@app.exception_handler(llm.Unavailable)
def ai_down(request: Request, error):
    print("AI unavailable:", error)
    return JSONResponse({"detail": AI_DOWN}, 503)


@app.exception_handler(RuntimeError)
def failed(request: Request, error):
    print("request failed:", error)
    return JSONResponse({"detail": "Could not reach your saved chats. Please try again"}, 502)


class Login(BaseModel):
    username: str
    password: str


class Q(BaseModel):
    question: str
    conversation_id: str | None = None
    choice: str | None = Field(default=None, max_length=40)   # the option button the user pressed
    edit: dict | None = None   # the Edit report panel: {group_by: [...], fields: [ids], filters: [...], keep_date: bool}
    request_id: str | None = Field(default=None, max_length=40)   # lets the Stop button name this question


class Stop(BaseModel):
    request_id: str = Field(max_length=40)


_running = {}   # (user, request_id) -> the user pressed Stop
_running_lock = threading.Lock()


def _finish(key):
    """Ends a running question. True if it was stopped; after this, Stop can no longer reach it."""
    with _running_lock:
        return _running.pop(key, False)


@app.post("/stop")
def stop(q: Stop, s=Depends(signed_in)):
    key = (s["user"], q.request_id)
    with _running_lock:
        if key not in _running:
            return {"stopped": False}   # already answered: the page shows that answer
        _running[key] = True
    return {"stopped": True}


class Rename(BaseModel):
    title: str


class Share(BaseModel):
    kind: str = Field(pattern="^(prompt|chat)$")
    conversation_id: str | None = None
    text: str = Field(default="", max_length=2000)


def is_admin(user):
    return user.lower() in config.ADMINS


def admin_only(s=Depends(signed_in)):
    if not is_admin(s["user"]):
        raise HTTPException(403, "Only the admin can see shared items")
    return s


@app.post("/share")
def share(body: Share, s=Depends(signed_in)):
    """The user sends one prompt, or a copy of one of their own chats, to the admin."""
    if not config.ADMINS:
        raise HTTPException(400, "No admin is set up to receive shared items")
    if limited(f"share:{s['user']}", 20, 300):
        raise HTTPException(429, "You're sharing too quickly. Please wait a minute")
    if body.kind == "prompt":
        title = body.text.strip()
        if not title:
            raise HTTPException(400, "Nothing to share")
        messages = [{"role": "user", "content": title}]
    else:
        conv = storage.get_conversation(body.conversation_id or "", s["user"])
        if not conv:
            raise HTTPException(404, "Chat not found")
        title = conv["title"]
        messages = [{k: m.get(k) for k in ("role", "content", "intent", "rows", "sections")} for m in storage.get_messages(conv["id"])]
    storage.add_share(s["user"], s["full_name"], body.kind, title, messages)
    return {"ok": True}


@app.get("/shared")
def shared_list(s=Depends(admin_only)):
    return storage.list_shares()


@app.get("/shared/{sid}")
def shared_item(sid: int, s=Depends(admin_only)):
    item = storage.get_share(sid)
    if not item:
        raise HTTPException(404, "Not found")
    return item


@app.delete("/shared/{sid}")
def shared_remove(sid: int, s=Depends(admin_only)):
    storage.delete_share(sid)
    return storage.list_shares()


@app.get("/health")
def health():
    return {"ok": True, "doctype": config.DOCTYPE}


# ------------------------------------------------------------------ auth
@app.post("/auth/login")
def login(body: Login, request: Request):
    ip = request.client.host if request.client else "?"
    uname = body.username.strip().lower()[:120]
    if not uname or not body.password or len(body.password) > 200:
        raise HTTPException(400, "Enter your ERP username and password")
    if limited(f"login:{ip}:{uname}", 8, 600) or limited(f"login-ip:{ip}", 40, 600):
        raise HTTPException(429, "Too many sign-in attempts. Wait a few minutes and try again")
    try:
        who = auth.erp_login(uname, body.password)
    except auth.LoginFailed as e:
        raise HTTPException(401, str(e))
    token = storage.create_session(who["user"], who["full_name"])
    auth.SESSIONS[token] = who["cookies"]
    return {"token": token, "user": who["user"], "full_name": who["full_name"], "is_admin": is_admin(who["user"])}


@app.get("/auth/me")
def me(s=Depends(signed_in)):
    return {"user": s["user"], "full_name": s["full_name"], "is_admin": is_admin(s["user"])}


@app.post("/auth/logout")
def logout(authorization: str = Header(default="")):
    if authorization.lower().startswith("bearer "):
        _end_session(authorization[7:].strip())
    return {"ok": True}


# ------------------------------------------------------------------ conversations (private to the signed-in user)
@app.get("/chats")
def chats(s=Depends(signed_in)):
    return storage.list_conversations(s["user"])


@app.get("/chats/{cid}")
def chat(cid: str, s=Depends(signed_in)):
    conv = storage.get_conversation(cid, s["user"])
    if not conv:
        raise HTTPException(404, "conversation not found")
    msgs = storage.get_messages(cid)
    for m in msgs:
        m.pop("sql", None)  # SQL is never sent to the browser
    return {"conversation": conv, "messages": msgs}


@app.get("/chats/{cid}/report")
def report(cid: str, s=Depends(signed_in)):
    """The current report's groupings, picked fields, filters and date, for the Edit report panel."""
    if not storage.get_conversation(cid, s["user"]):
        raise HTTPException(404, "conversation not found")
    return context.report_view(storage.get_state(cid))


@app.get("/fields")
def field_search(q: str = "", s=Depends(signed_in)):
    """Suggestions for the Add field search."""
    return [{k: f[k] for k in ("id", "label", "kind", "where")} for f in fields.search(q[:60])]


@app.patch("/chats/{cid}")
def rename(cid: str, body: Rename, s=Depends(signed_in)):
    if not storage.get_conversation(cid, s["user"]):
        raise HTTPException(404, "conversation not found")
    storage.rename(cid, s["user"], body.title)
    return storage.get_conversation(cid, s["user"])


@app.delete("/chats/{cid}")
def remove(cid: str, s=Depends(signed_in)):
    storage.delete(cid, s["user"])
    return {"ok": True}


_NOT_A_TITLE = re.compile(r"(?i)^(?:i\b|i['’]|hello\b|hi\b|hey\b|sorry\b|sure\b|okay\b|here\b)")


def reply_like(title):
    """The model answered the message instead of naming it ("I'm not able to pull that information...")."""
    return len(title.split()) > 8 or bool(_NOT_A_TITLE.match(title))


def _make_title(question, answer):
    """ChatGPT-style short conversation name; falls back to the question's first words."""
    if re.fullmatch(r"(?i)\W*(?:hi+|hello+|hey+|good (?:morning|afternoon|evening))\W*", question):
        return "Greeting"   # nothing to name yet
    try:
        t = rag.cloud_chat([
            {"role": "system", "content": "You name chats. Reply with ONLY a 2-5 word title describing what the user asked about. "
             "Never answer, greet or apologise. Title case, no quotes, no trailing punctuation."},
            {"role": "user", "content": f"Name this chat.\n<question>{question[:300]}</question>\n<reply>{(answer or '')[:300]}</reply>"}],
            max_wait=0)   # a title is not worth waiting for
        t = (t.strip().splitlines() or [""])[0].replace("*", "").replace("#", "").strip().strip('"\'').rstrip(".")
        if t and not reply_like(t):
            return t[:60]
    except Exception:
        pass
    return question.strip()[:40] or DEFAULT_TITLE


def _as_user(erp, job, *args):
    """A job that runs after the reply, still under the asker's ERP session."""
    with auth.acting_as(erp):
        job(*args)


def _title_later(cid, user, provisional, question, answer):
    """Runs after the reply: replaces the provisional title, unless the user has renamed the chat meanwhile."""
    title = _make_title(question, answer)
    conv = storage.get_conversation(cid, user)
    if conv and conv["title"] == provisional:
        storage.rename(cid, user, title)


RECENT = 8        # newest messages sent verbatim
SUMMARIZE_AT = 6  # older, not-yet-summarised messages that trigger a summary update


def _context(cid):
    """Context for the router: newest messages verbatim + rolling summary of older ones + the last data table."""
    msgs = storage.get_messages(cid)
    history = [{"role": m["role"], "content": m["content"]} for m in msgs[-RECENT:]]
    last = {}
    for m in reversed(msgs):
        if m["role"] == "assistant" and m.get("intent") == "data":
            rows = m["rows"] or [r for s in m.get("sections", []) for r in s["rows"][:8]]
            last = {"question": m.get("question") or "", "rows": rows[:60], "total": len(rows), "sql": m.get("sql") or ""}
            break
    return history, last, storage.get_summary(cid)[0]


def _maybe_summarize(cid):
    """Runs in the background after a reply: folds messages older than the recent window into the summary."""
    try:
        msgs = storage.get_messages(cid)
        summary, upto = storage.get_summary(cid)
        older = msgs[:-RECENT]
        fresh = [m for m in older if m["id"] > upto]
        if len(fresh) >= SUMMARIZE_AT:
            storage.set_summary(cid, rag.summarize(summary, fresh), older[-1]["id"])
    except Exception as e:
        print("summary failed:", e)


# ------------------------------------------------------------------ long-term memory (private to each user)
class Memory(BaseModel):
    text: str


@app.get("/memories")
def memories(s=Depends(signed_in)):
    return storage.list_memories(s["user"])


@app.post("/memories")
def add_memory(body: Memory, s=Depends(signed_in)):
    if not body.text.strip():
        raise HTTPException(400, "Write what the assistant should remember")
    storage.add_memory(s["user"], body.text)
    return storage.list_memories(s["user"])


@app.delete("/memories/{mid}")
def del_memory(mid: int, s=Depends(signed_in)):
    storage.delete_memory(s["user"], mid)
    return storage.list_memories(s["user"])


@app.delete("/memories")
def clear_memories(s=Depends(signed_in)):
    storage.clear_memories(s["user"])
    return []


# ------------------------------------------------------------------ scheduled reports (private to each user)
class Schedule(BaseModel):
    title: str = Field(default="", max_length=60)
    question: str = Field(default="", max_length=500)
    conversation_id: str | None = None   # given: schedule that chat's current report, as it was built
    every: str = Field(max_length=10)
    at: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    weekday: int = Field(default=0, ge=0, le=6)
    tz: str = Field(max_length=60)


@app.get("/schedules")
def schedule_list(s=Depends(signed_in)):
    return schedules.listing(s["user"])


@app.post("/schedules")
def schedule_add(body: Schedule, s=Depends(signed_in)):
    user, question = s["user"], body.question.strip()
    try:
        schedules.check_when(body.every, body.at, body.weekday, body.tz)
        schedules.check_room(user)
        if body.conversation_id:
            if not storage.get_conversation(body.conversation_id, user):
                raise HTTPException(404, "Chat not found")
            state = storage.get_state(body.conversation_id)
            question = state["turns"][-1]["question"] if state and state.get("turns") else ""
        else:   # a typed question or a template: answered once now, so that its query can be saved
            if not question:
                raise HTTPException(400, "Write the question for the report")
            if limited(f"ask:{user}", config.RATE_LIMIT, 300):
                raise HTTPException(429, "You're asking too quickly. Please wait a minute")
            with auth.acting_as(s["erp"]):
                result = rag.ask(question, [], {}, storage.list_memories(user), "", erp=s["erp"])
            state = result.get("state") if result.get("sql") else None
            if not state:
                raise HTTPException(400, "That question needs a choice or more detail. Ask it in the chat first, "
                                         "then press the clock icon under it")
        schedules.add(user, body.title.strip() or question, question, state, body.every, body.at, body.weekday, body.tz)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except llm.Busy:
        raise HTTPException(429, "The AI service has reached its per-minute limit. Please try again in a minute")
    except sql_guard.SQLRejected:
        raise HTTPException(400, "I couldn't turn that into a reliable lookup. Please rephrase it")
    return schedules.listing(user)


@app.post("/schedules/{sid}/run")
def schedule_run(sid: str, s=Depends(signed_in)):
    if limited(f"run:{s['user']}", 10, 300):
        raise HTTPException(429, "Please wait a few minutes before running again")
    schedules.run_now(s["user"], sid)
    return schedules.listing(s["user"])


@app.delete("/schedules/{sid}")
def schedule_remove(sid: str, s=Depends(signed_in)):
    schedules.remove(s["user"], sid)
    return schedules.listing(s["user"])


@app.post("/ask")
def ask(q: Q, background: BackgroundTasks, s=Depends(signed_in)):
    user = s["user"]
    question = q.question.strip()
    if not question or len(question) > 500:
        raise HTTPException(400, "question must be 1-500 characters")
    if limited(f"ask:{user}", config.RATE_LIMIT, 300):
        raise HTTPException(429, "You're asking too quickly. Please wait a minute")
    conv = storage.get_conversation(q.conversation_id, user) if q.conversation_id else None
    new_chat = not conv
    if new_chat:
        conv = storage.create_conversation(user, DEFAULT_TITLE)
    cid = conv["id"]
    key = (user, q.request_id)
    if q.request_id:
        with _running_lock:
            _running[key] = False

    def stopped():   # nothing of a stopped question is kept: no messages, memory or report changes
        if not _finish(key):
            return False
        if new_chat:
            storage.delete(cid, user)
        return True
    history, last, summary = _context(cid)
    memories = storage.list_memories(user)
    try:
        with auth.acting_as(s["erp"]):
            result = rag.ask(question, history, last, memories, summary, erp=s["erp"], state=storage.get_state(cid), choice=q.choice,
                             edit=clean_edit(q.edit) if q.edit is not None else None)
        if stopped():
            return {"stopped": True}
        if q.edit is not None:
            question = result["question"]   # the edit in words is what the chat keeps
        if result["intent"] == "remember":
            saved = storage.add_memory(user, result["answer"])
            result.update(intent="chat", answer=f"Saved to your memory: “{saved}”. I'll apply this in all your chats. "
                          "You can review or remove it any time from **Memory** in the sidebar.")
        elif result["intent"] == "forget":
            gone = storage.forget(user, result["answer"])
            result.update(intent="chat", answer=("Removed from your memory: " + "; ".join(f"“{g}”" for g in gone) + ".")
                          if gone else "I couldn't find a saved memory matching that. Open **Memory** in the sidebar to see what's saved.")
    except auth.SessionExpired:
        _end_session(s["token"])
        raise HTTPException(401, "Your ERP session has expired. Please sign in again")
    except auth.NotPermitted:
        raise HTTPException(403, "Your ERP account is not allowed to use this data or the AI service")
    except llm.Busy as e:
        print("AI rate limit:", e)
        raise HTTPException(429, "The AI service has reached its per-minute limit. Please try again in a minute")
    except llm.Unavailable as e:
        print("AI unavailable:", e)
        if new_chat:
            storage.delete(cid, user)   # an unanswered first question leaves no empty chat behind
        raise HTTPException(503, AI_DOWN)
    except sql_guard.SQLRejected as e:
        if stopped():
            return {"stopped": True}
        print("SQL rejected:", e)
        result = {"question": question, "intent": "error", "rows": [],
                  "answer": "I couldn't turn that into a reliable lookup. Could you rephrase it or add a bit more detail "
                            "(for example which field or value you mean)?"}
    except Exception as e:
        print("ask failed:", e)
        raise HTTPException(502, "Something went wrong while answering. Please try again")
    finally:
        _finish(key)
    schedules.save_answer(cid, question, result)   # also takes the query and report settings out of what is sent back
    title = conv["title"]
    first = title == DEFAULT_TITLE
    if first:   # the first words of the question for now; the written title follows without delaying the reply
        title = question[:40]
        storage.rename(cid, user, title)
        title = storage.get_conversation(cid, user)["title"]
        background.add_task(_as_user, s["erp"], _title_later, cid, user, title, question, result.get("answer"))
    background.add_task(_as_user, s["erp"], _maybe_summarize, cid)   # keeps long conversations within the context window
    background.add_task(_as_user, None, refresh.check)           # hourly: describe and embed fields newly added in the ERP
    return {**result, "conversation_id": cid, "title": title, "title_pending": first}


@app.get("/", response_class=HTMLResponse)
def ui():
    """Same chat UI served by the backend itself (same-origin). It shows the same sign-in screen."""
    rd = lambda f: open(os.path.join(os.path.dirname(__file__), "webpage", f), encoding="utf8").read()
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>Partner Directory Assistant</title><style>body{{margin:0}}{rd('chatbot.css')}</style>"
            f"{rd('chatbot.html')}<script>window.RAG_API=location.origin;</script><script>{rd('chatbot.js')}</script>")
